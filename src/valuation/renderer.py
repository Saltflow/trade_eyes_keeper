"""Trusted HTML only. No script, navigation, remote asset or user-selected path."""

from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from html import escape
from pathlib import Path
from string import Template
from typing import Callable

from . import Rejected, charts
from .runner import _terminate_tree, check_budget

TEMPLATE_PATH = Path(__file__).parents[1] / "templates/valuation_report.html"


def _text(value: object) -> str:
    return escape(str(value))


def _table(headers: list, rows: list) -> str:
    if not rows:
        return ""

    def row(values, tag):
        return "<tr>" + "".join(f"<{tag}>{_text(v)}</{tag}>" for v in values) + "</tr>"

    return (
        "<table><thead>"
        + row(headers, "th")
        + "</thead><tbody>"
        + "".join(row(r, "td") for r in rows)
        + "</tbody></table>"
    )


def html(view: dict, folder: Path) -> str:
    snapshot = view["snapshot_id"]
    if not re.fullmatch("[a-f0-9]{32}", snapshot):
        raise Rejected("snapshot_invalid")
    kind = "无法估值 · 资料说明" if view["unvalued"] else "单股估值研究"
    chunks = []
    for i, panel in enumerate(view["panels"], 1):
        key = panel["key"]
        note = _text(panel["explanation"])
        if key == "overview":
            chunks.append(f"""<div id="overview"><header><b>TEK　 /　01　 {kind}</b>
            <h1>{_text(view["title"])}</h1><div class="dates">{_text(panel["period"]).replace(" · ", " · <wbr>")}</div>
            <p><strong>{panel["price"]}</strong>{_text(panel["unit"])} <span>{_text(panel["basis"])}</span></p>
            {note}</header><aside>{_text(panel["warning"])}</aside>""")
        else:
            status = {"available": "可用", "partial": "部分可用", "missing": "缺项"}[
                panel["status"]
            ]
            chunks.append(
                f'<section id="{key}"><h2><i>{i:02}</i>{_text(panel["title"])}</h2><small>{_text(panel["unit"])}　 /　{_text(panel["period"])}　 /　{status}</small>'
            )
            if panel["series"]:
                png = charts.draw(panel)
                (folder / (key + ".png")).write_bytes(png)
                if key == "scenario":
                    from io import BytesIO

                    from PIL import Image

                    thumbnail = Image.open(BytesIO(png))
                    thumbnail.thumbnail((600, 300))
                    thumbnail.save(folder / "preview.png")
                data = base64.b64encode(png).decode()
                chunks.append(
                    f'<figure><img alt="{_text(panel["title"])}" src="data:image/png;base64,{data}"><figcaption>图 {i:02}　{note}</figcaption></figure>'
                )
            else:
                chunks.append(f"<p>{note}</p>")
            chunks.append(_table(panel["headers"], panel["rows"]))
            if gap := panel["missing_reason"]:
                chunks.append(f"<aside>{_text(gap)}</aside>")
            if notes := panel.get("notes"):
                chunks.append(
                    "<ul>" + "".join(f"<li>{_text(t)}</li>" for t in notes) + "</ul>"
                )
            if sources := panel.get("sources"):
                chunks.append(_table(["取数时间", "来源地址", "来源 SHA-256"], sources))
        chunks.append(
            "<footer>" + " · ".join(map(_text, panel["source_paths"])) + "</footer>"
        )
        chunks.append("</div>" if key == "overview" else "</section>")
    return Template(TEMPLATE_PATH.read_text("utf8")).substitute(
        title=_text(view["title"]),
        kind=kind,
        snapshot=snapshot,
        content="".join(chunks),
    )


def browser() -> str:
    for name in (
        "chromium",
        "chromium-browser",
        "google-chrome",
        "chrome-headless-shell",
    ):
        if path := shutil.which(name):
            return path
    if os.name == "nt":
        home = Path(os.environ["LOCALAPPDATA"]) / "ms-playwright"
        for exe in sorted(
            home.glob("chromium_headless_shell-*/*/chrome-headless-shell.exe"),
            reverse=True,
        ):
            return str(exe)
        edge = Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")
        if edge.is_file():
            return str(edge)
    raise RuntimeError("chromium_missing")


def print_pdf(folder: Path, deadline: float, cancelled: Callable[[], bool]) -> None:
    pdf = folder / "report.pdf"
    with tempfile.TemporaryDirectory(dir=folder, ignore_cleanup_errors=True) as profile:
        if sys.platform == "linux":
            # The production systemd service has no browser. Render the same
            # self-contained HTML in an isolated child with no external fetches.
            command = [
                sys.executable,
                "-I",
                "-B",
                "-c",
                """import sys
from pathlib import Path
from weasyprint import HTML, default_url_fetcher

def image_only(url, *args, **kwargs):
    if not url.startswith("data:image/png;base64,"):
        raise ValueError("only embedded chart images are allowed")
    return default_url_fetcher(url)

source = Path(sys.argv[1]).read_text(encoding="utf-8")
HTML(string=source, url_fetcher=image_only).write_pdf(sys.argv[2])
""",
                str(folder / "report.html"),
                str(pdf),
            ]
        else:
            command = [
                browser(),
                "--headless",
                "--disable-gpu",
                "--disable-background-networking",
                "--disable-extensions",
                "--no-first-run",
                "--no-pdf-header-footer",
                "--host-resolver-rules=MAP * ~NOTFOUND",
                "--user-data-dir=" + profile,
                "--print-to-pdf=" + str(pdf),
                (folder / "report.html").as_uri(),
            ]
            if os.name == "nt":
                command[1:1] = ["--single-process", "--in-process-gpu"]
        with subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        ) as child:
            try:
                while child.poll() is None:
                    check_budget(deadline, cancelled)
                    time.sleep(0.1)
            finally:
                if child.returncode is None:
                    _terminate_tree(child)
            if child.returncode:
                raise RuntimeError("pdf_failed")


def _has_embedded_fonts(pdf) -> bool:
    """Follow PDF resources, including WeasyPrint compressed object streams."""
    for page in pdf.pages:
        fonts = page["/Resources"].get("/Font")
        if not fonts:
            continue
        for ref in fonts.get_object().values():
            font = ref.get_object()
            children = font.get("/DescendantFonts")
            for face in children.get_object() if children else (font,):
                descriptor = face.get_object().get("/FontDescriptor")
                if descriptor:
                    for key in ("/FontFile", "/FontFile2", "/FontFile3"):
                        stream = descriptor.get_object().get(key)
                        if stream and stream.get_object().get_data():
                            return True
    return False


def render(
    view: dict, folder: Path, deadline: float, cancelled: Callable[[], bool]
) -> None:
    from pypdf import PdfReader

    charts.font_path()
    (folder / "report.html").write_text(html(view, folder), encoding="utf8")
    print_pdf(folder, deadline, cancelled)
    pdf = PdfReader(folder / "report.pdf")
    if not pdf.pages or any(
        view["snapshot_id"] not in page.extract_text() for page in pdf.pages
    ):
        raise RuntimeError("pdf_footer_missing")
    if not _has_embedded_fonts(pdf):
        raise RuntimeError("pdf_fonts_missing")
