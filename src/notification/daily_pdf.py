"""Shared daily PDF: assessed quotes, current fundamentals and events."""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from pathlib import Path

import pandas as pd

from ..markets import _detect_fine_group
from .announcement_context import AnnouncementContext, render_announcement_context
from .report_builders import (
    build_announcement_notes,
    build_daily_event_rows,
    daily_event_display_rows,
    group_daily_event_rows,
    report_data_readiness,
)

logger = logging.getLogger(__name__)


def _converter_probe_preamble() -> str:
    """Cache the real driver probe before a large Unix TeX process can fork."""
    import subprocess

    result = subprocess.run(
        ["extractbb", "--version"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    lines = result.stdout.splitlines()
    first = next((line for line in lines if line.strip()), "")
    if (
        result.returncode != 0
        or not re.search(r"\bVersion +[0-9]{8}(?: +|$)", first)
        or len(re.findall(r"\bVersion\b", first)) != 1
        or not first.isascii()
        or any(character in first for character in "\\{}%#$&^_~")
        or any(not 32 <= ord(character) < 127 for character in first)
    ):
        raise ValueError("Unrecognized converter version probe")
    # Only this exact command uses the cached, actual first line. All other
    # commands retain the original public conditional and catcode setup. The
    # backend still parses the version and selects its own color/link behavior.
    return (
        "\\ExplSyntaxOn\n"
        r"\cs_new_eq:NN \tradeeyes_original_shell:nnNTF \sys_get_shell:nnNTF"
        "\n"
        r"\cs_set_protected:Npn \sys_get_shell:nnNTF #1#2#3#4#5"
        "\n{\n"
        r"\str_if_eq:nnTF {#1} {extractbb~--version}"
        "\n{\n"
        r"\cs_gset_eq:NN \sys_get_shell:nnNTF \tradeeyes_original_shell:nnNTF"
        "\n"
        r"\sys_if_shell:TF"
        "\n{\n"
        r"\tl_set_rescan:Nnn #3 {#2} {" + first.replace(" ", "~") + "~}\n#4\n}\n{\n"
        r"\tradeeyes_original_shell:nnNTF {#1} {#2} #3 {#4} {#5}"
        "\n}\n}\n{\n"
        r"\tradeeyes_original_shell:nnNTF {#1} {#2} #3 {#4} {#5}"
        "\n}\n}\n\\ExplSyntaxOff\n"
    )


def _compile_pdf(tex_file: Path) -> bytes | None:
    """Release XeTeX memory before converting the final XDV to PDF."""
    import subprocess

    if os.name != "nt":
        preamble = _converter_probe_preamble()
        if preamble:
            tex_file.write_text(
                preamble + tex_file.read_text(encoding="utf-8"), encoding="utf-8"
            )
    xdv_file = tex_file.with_suffix(".xdv")
    for _ in range(2):  # Preserve both passes for cross references.
        # A failed later pass must not reuse the previous pass's output.
        xdv_file.unlink(missing_ok=True)
        result = subprocess.run(
            [
                "xelatex",
                "-no-pdf",
                "-interaction=nonstopmode",
                "-output-directory",
                str(tex_file.parent),
                str(tex_file),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if result.returncode != 0:
            log_file = tex_file.with_suffix(".log")
            log_tail = ""
            if log_file.exists():
                lines = log_file.read_text(errors="replace").split("\n")
                for index, line in enumerate(lines):
                    if line.startswith("!"):
                        log_tail = "\\n".join(lines[max(0, index - 1) : index + 5])
                        break
            logger.warning("xelatex 编译问题: %s", log_tail or result.stderr[-200:])

    if not xdv_file.exists():
        logger.error("xelatex 未产出 XDV")
        return None

    pdf_file = tex_file.with_suffix(".pdf")
    pdf_file.unlink(missing_ok=True)
    # These are XeTeX's default converter flags. Running after XeTeX exits
    # avoids its fork/exec briefly duplicating the resident TeX memory on Linux.
    result = subprocess.run(
        ["xdvipdfmx", "-q", "-E", "-o", str(pdf_file), str(xdv_file)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0 or not pdf_file.exists():
        logger.error("XDV 转 PDF 失败: %s", result.stderr[-200:])
        return None
    pdf_bytes = pdf_file.read_bytes()
    if not pdf_bytes.startswith(b"%PDF-"):
        logger.error("XDV 转换结果不是有效的 PDF 文件头")
        return None
    logger.info("日报 PDF 生成成功 (%d bytes)", len(pdf_bytes))
    return pdf_bytes


def generate_daily_pdf(
    session,
    stock_data,
    *,
    get_server_info,
    context: AnnouncementContext | None = None,
    valuation: str = "",
) -> bytes | None:
    """生成日报 PDF（xelatex 编译 LaTeX 模板），返回 bytes"""
    import tempfile

    from .report_policy import (
        FUNDAMENTAL_COLUMNS,
        PRICE_COLORS,
        ROE_ESTIMATE_NOTE,
        fundamental_rows,
        implied_ke,
        price_movement,
        quote_presentation,
        quote_status_summary,
    )

    config = getattr(session, "config", {})
    try:
        # ── LaTeX 转义函数 (必须在使用前定义) ──
        def _esc(s):
            """LaTeX 转义"""
            escaped = {
                "\\": r"\textbackslash{}",
                "&": r"\&",
                "%": r"\%",
                "#": r"\#",
                "$": r"\$",
                "_": r"\_",
                "{": r"\{",
                "}": r"\}",
                "~": r"\textasciitilde{}",
                "^": r"\textasciicircum{}",
            }
            return "".join(escaped.get(char, char) for char in str(s))

        kpi_buy = str(len(stock_data))
        readiness = report_data_readiness(session)
        kpi_s = "数据就绪" if readiness["status"] == "ready" else "未评估"
        kpi_color_s = "navy"
        readiness_section = r"{\small " + _esc(quote_status_summary(stock_data)) + "}"
        if readiness["status"] == "not_ready":
            kpi_s, kpi_color_s = "数据未就绪", "red"
            labels = {"a_share": "A股", "hk": "港股", "us": "美股"}
            issues = [
                f"{labels.get(group, group)}：{status}"
                for group, status in readiness["analysis_issues"].items()
            ]
            if readiness["missing_codes"]:
                issues.append("缺少标的：" + "、".join(readiness["missing_codes"]))
            if readiness["error_count"]:
                issues.append(f"采集错误：{readiness['error_count']}项")
            if readiness.get("announcement_issues"):
                issues.append(
                    f"公告覆盖缺口：{len(readiness['announcement_issues'])}只（见事件速览）"
                )
            if readiness.get("quote_issues"):
                issues.append(
                    f"报价缺口或字段不完整：{len(readiness['quote_issues'])}只"
                    "（逐项原因见行情表）"
                )
            readiness_section += (
                r"\par {\color{red}\small 数据未就绪："
                + _esc("；".join(issues))
                + "}"
            )
        events = build_daily_event_rows(
            getattr(session, "announcements", None),
            getattr(session, "placements", None),
            stock_data,
            getattr(session, "dividend_events", None),
            as_of=getattr(session, "created_at", None),
            config=config,
        )
        events_section = ""
        notes = build_announcement_notes(
            getattr(session, "announcement_diagnostics", None)
        )
        if events or notes:
            event_lines = [
                r"\begingroup",
                r"\section*{\color{navy}事件速览}",
                r"\small\begin{longtable}{p{.14\textwidth}p{.80\textwidth}}",
                r"\toprule 日期 & 详情 \\ \midrule\endhead",
            ]
            for group in group_daily_event_rows(events):
                event_lines.append(
                    r"\rowcolor{navy!8}\multicolumn{2}{l}{\textbf{"
                    + _esc(group["category"])
                    + r"}} \\*"
                )
                for row in group["rows"]:
                    for display in daily_event_display_rows(row):
                        detail = _esc(display["detail"])
                        for link in display["source_links"]:
                            label = "原文" + (
                                f" · {link['ref']}" if link["ref"] else ""
                            )
                            detail += (
                                r"\newline\href{"
                                + _esc(link["url"])
                                + "}{"
                                + _esc(label)
                                + "}"
                            )
                        event_lines.append(
                            _esc(display["date"]) + " & " + detail + r" \\"
                        )
            event_lines.extend("— & " + _esc(note) + r" \\" for note in notes)
            event_lines.extend([r"\bottomrule\end{longtable}", r"\endgroup"])
            events_section = "\n".join(event_lines)

        header_cols = [
            "标的",
            "开盘",
            "前收",
            "报价",
            "PE",
            "PB",
            "隐含 Ke",
            "ROE%",
        ]
        table_rows = []
        by_code = {str(row["stock_code"]): row for _, row in stock_data.iterrows()}
        fundamental = {
            row[0]: dict(zip((key for key, _ in FUNDAMENTAL_COLUMNS), row))
            for row in fundamental_rows(stock_data)
        }
        from .report_policy import DISPLAY_MARKETS

        for group, label in DISPLAY_MARKETS.items():
            codes = sorted(
                code for code in by_code if _detect_fine_group(code) == group
            )
            if not codes:
                continue
            table_rows.append(
                r"\rowcolor{navy!8}\multicolumn{8}{l}{\textbf{"
                + label
                + f" · {len(codes)}只"
                + r"}} \\*"
            )
            for code in codes:
                row, display = by_code[code], fundamental[code]
                quote = quote_presentation(row)
                usable = row.get("quote_status") != "unavailable"
                direction, change = price_movement(
                    row.get("close") if usable else None,
                    row.get("prev_close") if usable else None,
                )
                color = PRICE_COLORS[direction].lstrip("#")
                current = (
                    r"\textcolor[HTML]{"
                    + color
                    + r"}{\shortstack[r]{\textbf{"
                    + _esc(display["close"])
                    + r"}\\{\tiny "
                    + _esc(change)
                    + "}}}"
                )
                ke = implied_ke(row.get("pe_ratio"))
                instrument = (
                    r"\textbf{"
                    + _esc(code)
                    + r"}\newline "
                    + _esc(display["stock_name"])
                    + r"\newline {\tiny "
                    + _esc(quote["label"])
                    + r"\newline "
                    + _esc(quote["as_of"] or "源时间未知")
                    + (r"\newline " + _esc(quote["reason"]) if quote["reason"] else "")
                    + "}"
                )
                cells = [
                    instrument,
                    _esc(display["open"]),
                    _esc(display["prev_close"]),
                    current,
                    _esc(display["pe_ratio"]),
                    _esc(display["pb_ratio"]),
                    _esc(f"{ke:.1f}%" if ke is not None else "—"),
                    _esc(display["roe"]),
                ]
                table_rows.append(" & ".join(cells) + r" \\")
        table_section = (
            r"\scriptsize\renewcommand{\arraystretch}{1.35}\rowcolors{2}{white}{stripe}"
            + "\n"
            + r"\begin{longtable}{p{.25\textwidth}rrrrrrr}"
            + "\n"
            + r"\toprule "
            + " & ".join(_esc(label) for label in header_cols)
            + r" \\ \midrule\endhead"
            + "\n"
            + "\n".join(table_rows)
            + "\n"
            + r"\bottomrule\end{longtable}"
        )

        bt_text = (
            _esc(ROE_ESTIMATE_NOTE)
            + r"\par 每行标明行情状态与源时间；延迟采样不代表实时，最近收盘不代表盘中报价。"
            + r"缺口价格显示为 —，已有基本面独立保留。红涨绿跌，以报价相比前收计算。"
        )

        # 7. 渲染模板
        tex_path = Path(__file__).parent.parent / "templates" / "report_daily.tex"
        template = tex_path.read_text(encoding="utf-8").replace("\r\n", "\n")

        info = get_server_info()
        report_time = pd.Timestamp(
            getattr(session, "created_at", None) or datetime.now().astimezone()
        )
        report_time = (
            report_time.tz_localize("Asia/Shanghai")
            if report_time.tzinfo is None
            else report_time.tz_convert("Asia/Shanghai")
        )
        html = template.replace(
            "\\VAR{report_date}", report_time.strftime("%Y-%m-%d %A")
        )
        html = html.replace("\\VAR{server_hostname}", info.get("hostname", ""))
        html = html.replace(
            "\\VAR{release_label}", _esc(info.get("release_label", "未登记发布"))
        )
        html = html.replace("\\VAR{kpi_buy}", kpi_buy)
        html = html.replace("\\VAR{kpi_buy_label}", "监控标的")
        html = html.replace("\\VAR{kpi_s}", kpi_s)
        html = html.replace("\\VAR{kpi_color_s}", kpi_color_s)
        html = html.replace("\\VAR{readiness_section}", readiness_section)
        sections = []
        for block in getattr(session, "daily_options", ()):
            heading, _, details = block.partition("\n")
            sections.append(
                r"\par\medskip\noindent\begin{minipage}{\linewidth}\footnotesize\raggedright "
                + r"\textbf{\color{navy}"
                + _esc(heading)
                + r"}\par "
                + _esc(details).replace("\n", r"\par ")
                + r"\end{minipage}\par"
            )
        html = html.replace("\\VAR{events_section}", "\n".join([*sections, events_section]))
        html = html.replace("\\VAR{table_section}", table_section)
        html = html.replace("\\VAR{fundamental_note}", bt_text)
        if valuation:
            title, _, details = valuation.partition("\n\n")
            section = (
                r"\section*{\color{navy}" + _esc(title) + "}\n"
                r"\begingroup\small\raggedright "
                + _esc(details).replace("\n", r"\par ")
                + r"\par\endgroup"
            )
            html = html.replace(
                r"\begin{document}", r"\begin{document}" + "\n" + section, 1
            )

        context = (
            context if context is not None else render_announcement_context(config)
        )
        if context.context_text:
            context_lines = [
                r"\section*{\color{navy}公告触发}",
                r"\begingroup\small\raggedright",
            ]
            for line in context.lines:
                if line.url:
                    text = (
                        r"\href{" + _esc(line.url) + r"}{原文：" + _esc(line.url) + "}"
                    )
                else:
                    text = _esc(line.text).replace("\n", r"\par ")
                context_lines.append(text + r"\par")
            context_lines.append(r"\endgroup")
            html = html.replace(
                r"\begin{document}",
                r"\begin{document}" + "\n" + "\n".join(context_lines),
                1,
            )

        # 8. xelatex 编译
        with tempfile.TemporaryDirectory() as tmpdir:
            tex_file = Path(tmpdir) / "report.tex"
            tex_file.write_text(html, encoding="utf-8", newline="\n")

            return _compile_pdf(tex_file)

    except Exception as e:  # noqa: BLE001 -- classify report generation failure
        logger.error("生成日报 PDF 失败: %s", type(e).__name__)
        return None
