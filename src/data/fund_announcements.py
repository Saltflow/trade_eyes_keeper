"""Official fund disclosure metadata shared by report and research consumers."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from urllib.parse import urljoin, urlsplit

import requests
from zoneinfo import ZoneInfo

SSE_QUERY_URL = "https://query.sse.com.cn/commonQuery.do"
SSE_ORIGIN = "https://www.sse.com.cn"


class FundAnnouncementError(ValueError):
    """The official fund directory is incomplete or has conflicting identities."""


def is_fund_report(item: dict) -> bool:
    """Only periodic financial reports; prospectuses and notices stay separate."""
    title = str(item.get("title", ""))
    if re.search(r"摘要|提示|披露公告", title):
        return False
    return str(item.get("type", "")).removesuffix("/A") in {"N-CSR", "N-CSRS"} or bool(
        re.search(r"年度报告|中期报告|半年度报告|季度报告", title)
    )


# Report policy approved by the user on 2026-12-01 (B scope plus REIT audit).
# These are disclosure classes, not a blanket allowance for "临时报告/基金运作".
# Keep this policy separate from is_fund_report: research still wants reports.
ANNUAL_AUDIT_PATTERN = r"年(?:度)?审计报告"
PERIODIC_REPORT_PATTERN = r"年度报告|中期报告|半年度报告|季度报告|年报|半年报|季报"
FUND_NOTICE_RULES = {
    # A meeting/report can mention a dividend without being a distribution notice.
    # Document kinds precede subjects for title-only classification.
    "holder_meeting": r"(?:基金)?份额持有人大会|基金持有人大会|持有人大会",
    "annual_audit": ANNUAL_AUDIT_PATTERN,
    "periodic_report": PERIODIC_REPORT_PATTERN,
    "unit_change": r"(?:基金)?份额(?:折算|拆分|合并)|基金(?:拆分|折算)",
    "offering": r"扩募|新增(?:基金)?份额上市",
    "unlock": r"解除限售|解除锁定|限售份额上市|限售基金份额上市",
    "related_transaction": r"关联交易",
    "distribution": r"分红|收益分配|权益分派|利润分配|派息",
}
FUND_NOTICE_EXCLUSIONS = (
    r"招募说明书|产品资料概要|基金合同|托管协议|销售机构|销售服务费|费率|做市商",
    r"净值(?:披露|公告)|(?:份额|基金|资产)净值",
    r"年度评估报告|年评估报告|资产评估报告",
    rf"(?:{ANNUAL_AUDIT_PATTERN}|{PERIODIC_REPORT_PATTERN}).*?(?:摘要|提示|披露公告)",
    rf"(?:摘要|提示|披露公告).*?(?:{ANNUAL_AUDIT_PATTERN}|{PERIODIC_REPORT_PATTERN})",
)
# User acceptance correction, 2026-12-01: trading arrangements remain excluded,
# but an actual unit conversion/split/merger implementation or result can include
# related subscription/redemption changes. Merely saying "因份额折算暂停申赎"
# identifies a trading notice, not a unit-action announcement. Product documents,
# prospectuses and all other exclusions still win even for a unit-action title.
FUND_TRADING_EXCLUSIONS = (
    r"申购(?:及|和|与|、)?赎回|(?:暂停|恢复|开放|调整|办理|限制).*?(?:申购|赎回)",
    r"(?:申购|赎回).*?(?:安排|业务|清单)",
)
UNIT_CHANGE_SUBJECT_PATTERN = (
    r"(?:基金)?份额(?:折算|拆分|合并)(?:结果|方案|的公告|公告|暨|及|并)"
)
# A unit action inside a causal clause is not the notice's main action, even
# when the cause says "折算及..." or "拆分方案..." and otherwise matches above.
CAUSAL_TRADING_SUBJECT_PATTERN = (
    r"(?:因|由于)(?:本|该)?(?:基金)?份额(?:折算|拆分|合并).*?"
    r"(?:暂停|恢复|调整|限制|办理|开放).*?(?:申购|赎回)"
)
# Provider annual-report labels encompass standalone REIT annual audit reports.
# Compatibility does not collapse the output subtype: an audit stays an audit.
FUND_NOTICE_FAMILIES = {"annual_audit": "periodic_report"}
# Subject evidence for the approved REIT-only audit class. The official directory
# verifies the security; its explicit infrastructure-fund name also covers REITs
# not recognized by the legacy 508-prefix classifier. A manager's own audit is
# not a project/fund audit, even when listed in that fund's disclosure directory.
REIT_AUDIT_NAME = r"基础设施证券投资基金|基础设施基金"
NON_FUND_AUDIT_SUBJECT = (
    r"(?:基金管理(?:有限责任|股份有限|有限)?公司|管理人|托管人)"
    rf"(?:的)?(?:[0-9]{{4}}年?)?{ANNUAL_AUDIT_PATTERN}"
)
FUND_GENERIC_TYPES = {
    "",
    "其他",
    "其它",
    "其他公告",
    "定期报告",
    "临时报告",
    "基金运作",
    # Lifecycle labels say nothing about the subject; require an allowed title.
    "更正公告",
    "修订公告",
    "补充公告",
    "延期公告",
    "取消公告",
}


@dataclass(frozen=True)
class FundNoticeDecision:
    """Auditable local policy result; does not mutate the original disclosure."""

    kind: str | None
    reason: str
    title_kind: str | None = None
    source_kind: str | None = None
    unmapped_subtype: str | None = None


def _fund_notice_kinds(text: str) -> list[str]:
    return [
        kind for kind, pattern in FUND_NOTICE_RULES.items() if re.search(pattern, text)
    ]


def _fund_kinds_conflict(left: list[str], right: list[str]) -> bool:
    left_families = {FUND_NOTICE_FAMILIES.get(kind, kind) for kind in left}
    right_families = {FUND_NOTICE_FAMILIES.get(kind, kind) for kind in right}
    return bool(
        left_families and right_families and left_families.isdisjoint(right_families)
    )


def classify_fund_notice(item: dict) -> FundNoticeDecision:
    """Exclusions win; specific provider types must agree with explicit titles.

    CNINFO query category codes are not row classifications. Unknown numeric or
    ASCII announcementType codes are not guessed; titles remain the evidence.
    Unmapped provider labels are absent evidence, not a veto of an explicit title.
    A successful title fallback records the unmapped label for report diagnostics.
    Revisions/cancellations qualify only through an identifiable allowed subject.
    """
    title = str(item.get("title") or "")
    subtype = str(item.get("type") or "").strip()
    category = str(item.get("category") or "").strip()
    for pattern in FUND_NOTICE_EXCLUSIONS:
        if any(re.search(pattern, text) for text in (title, subtype, category)):
            return FundNoticeDecision(None, "excluded")
    trading_notice = any(
        re.search(pattern, text)
        for pattern in FUND_TRADING_EXCLUSIONS
        for text in (title, subtype, category)
    )
    unit_action_subject = re.search(
        UNIT_CHANGE_SUBJECT_PATTERN, title
    ) and not re.search(CAUSAL_TRADING_SUBJECT_PATTERN, title)
    if trading_notice and not unit_action_subject:
        return FundNoticeDecision(None, "excluded")
    title_kinds = _fund_notice_kinds(title)
    source_kinds = _fund_notice_kinds(subtype)
    category_kinds = _fund_notice_kinds(category)
    title_kind = next(iter(title_kinds), None)
    source_kind = next(iter(source_kinds), None)
    category_kind = next(iter(category_kinds), None)
    if _fund_kinds_conflict(source_kinds, category_kinds):
        return FundNoticeDecision(
            None, "classification_conflict", title_kind, source_kind
        )
    # Broad parent categories cannot by themselves admit a disclosure.
    if _fund_kinds_conflict(title_kinds, category_kinds):
        return FundNoticeDecision(
            None, "classification_conflict", title_kind, category_kind
        )
    if _fund_kinds_conflict(source_kinds, title_kinds):
        return FundNoticeDecision(
            None, "classification_conflict", title_kind, source_kind
        )
    unmapped_subtype = (
        subtype if subtype not in FUND_GENERIC_TYPES and source_kind is None else None
    )
    kind = source_kind or title_kind
    if title_kind == "annual_audit" and source_kind in {None, "periodic_report"}:
        kind = "annual_audit"
    if kind == "annual_audit":
        from ..instruments.classifier import classify_instrument
        from ..instruments.models import InstrumentType

        code = str(item.get("stock_code") or "")
        if re.search(NON_FUND_AUDIT_SUBJECT, title):
            return FundNoticeDecision(None, "non_fund_audit", title_kind, source_kind)
        if classify_instrument(
            code, name=title
        ) != InstrumentType.REIT and not re.search(REIT_AUDIT_NAME, title):
            return FundNoticeDecision(None, "not_reit_audit", title_kind, source_kind)
    reason = "accepted" if kind else "not_whitelisted"
    if kind and unmapped_subtype:
        reason = "accepted_title_unmapped_subtype"
    return FundNoticeDecision(kind, reason, title_kind, source_kind, unmapped_subtype)


class SseFundAnnouncementProvider:
    def __init__(
        self,
        *,
        http_get: Callable = requests.get,
        timeout: float = 20,
        page_size: int = 100,
        max_pages: int = 20,
        archive: Callable | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        if not 1 <= page_size <= 100 or max_pages < 1:
            raise ValueError("Invalid announcement pagination limits")
        self.http_get = http_get
        self.timeout = timeout
        self.page_size = page_size
        self.max_pages = max_pages
        self.archive = archive
        self.headers = (
            headers
            if headers is not None
            else {"User-Agent": "Mozilla/5.0", "Referer": SSE_ORIGIN + "/"}
        )

    def fetch_disclosures(self, code: str, start: date, end: date) -> list[dict]:
        """Project the shared exchange index into the ordinary disclosure contract."""
        from ..instruments.classifier import classify_instrument
        from ..instruments.models import InstrumentType

        records = []
        reit = classify_instrument(code) == InstrumentType.REIT
        rows = self.fetch(code, end, start=start) if reit else self.fetch(code, end)
        for row in rows:
            published = date.fromisoformat(row["SSEDATE"])
            if not start <= published <= end:
                continue
            url = urljoin(SSE_ORIGIN + "/", row["URL"])
            parsed = urlsplit(url)
            title = re.sub(r"<[^>]*>", "", str(row.get("TITLE", ""))).strip()
            if (
                not title
                or parsed.scheme != "https"
                or parsed.hostname not in {"www.sse.com.cn", "static.sse.com.cn"}
                or parsed.username
                or parsed.password
                or parsed.port not in (None, 443)
                or not parsed.path.lower().endswith(".pdf")
            ):
                raise FundAnnouncementError("SSE fund disclosure identity invalid")
            records.append(
                {
                    "stock_code": code,
                    "exchange": "sse",
                    "date": published.isoformat(),
                    "title": title,
                    "url": url,
                    "type": row.get("ORG_BULLETIN_TYPE_DESC", ""),
                    "category": row.get("BULLETIN_TYPE_DESC", ""),
                    "official_directory_row": row,
                }
            )
        return sorted(records, key=lambda r: (r["date"], r["url"]), reverse=True)

    def fetch(
        self, code: str, end: date, *, start: date | None = None
    ) -> list[dict]:
        """Read every page for this fund; never substitute another fund's rows."""
        rows, seen_urls = [], set()
        total = None
        for page in range(1, self.max_pages + 1):
            params = {
                "isPagination": "true",
                "pageHelp.pageSize": self.page_size,
                "pageHelp.pageNo": page,
                "pageHelp.beginPage": page,
                "pageHelp.endPage": page,
                "pageHelp.cacheSize": 1,
                "type": "inParams",
                "sqlId": "COMMON_PL_JJXX_JJGG_NEW_L",
                "TITLE": "",
                "SECURITY_CODE": code,
                "BULLETIN_TYPE": "",
                "START_DATE": "",
                "END_DATE": end.isoformat(),
                "DATE_DESC": 1,
            }
            endpoint = SSE_QUERY_URL
            if start is not None:
                # The SSE public REITs tab uses its own bulletin index. The
                # regular fund index can contain only the original listing.
                endpoint = "https://query.sse.com.cn/commonSoaQuery.do"
                params = {
                    "sqlId": "REITS_BULLETIN",
                    "fundCode": code,
                    "startDate": start.isoformat(),
                    "endDate": end.isoformat(),
                    "isPagination": "true",
                    "pageHelp.pageSize": self.page_size,
                    "pageHelp.pageNo": page,
                    "title": "",
                    "reitsBulletinType": "",
                }
            response = self.http_get(
                endpoint,
                params=params,
                headers=self.headers,
                timeout=self.timeout,
            )
            response.raise_for_status()
            data = response.json()
            if self.archive:
                self.archive(
                    json.dumps(
                        {"url": endpoint, "params": params, "response": data},
                        ensure_ascii=False,
                        sort_keys=True,
                    ).encode("utf-8"),
                    "index.json",
                )
            if not isinstance(data, dict) or any(
                data.get(key) for key in ("actionErrors", "fieldErrors")
            ):
                raise FundAnnouncementError("SSE index returned an error")
            pagination = data.get("pageHelp") or {}
            try:
                reported_total = int(pagination["total"])
                returned_page = int(pagination["pageNo"])
            except (TypeError, ValueError, KeyError) as exc:
                raise FundAnnouncementError("SSE pagination metadata missing") from exc
            if returned_page != page or reported_total < 0:
                raise FundAnnouncementError("SSE pagination metadata invalid")
            if total is None:
                total = reported_total
            elif total != reported_total:
                raise FundAnnouncementError("SSE index changed during pagination")
            batch = data.get("result")
            if not isinstance(batch, list) or len(rows) + len(batch) > total:
                raise FundAnnouncementError("SSE index row count is invalid")
            if start is not None and data.get("sqlId") != "REITS_BULLETIN":
                raise FundAnnouncementError("Invalid REIT bulletin index")
            for row in batch:
                if start is not None:
                    try:
                        published = date.fromisoformat(row["sseDate"])
                    except (KeyError, ValueError, TypeError) as exc:
                        raise FundAnnouncementError("Invalid REIT bulletin date") from exc
                    if not start <= published <= end:
                        raise FundAnnouncementError("Invalid REIT bulletin window")
                    row = {
                        **row,
                        "SECURITY_CODE": row.get("securityCode"),
                        "SSEDATE": row["sseDate"],
                        "TITLE": row.get("title") or "",
                        "URL": row.get("url"),
                    }
                if (
                    not isinstance(row, dict)
                    or str(row.get("SECURITY_CODE", "")) != code
                    or not row.get("URL")
                ):
                    raise FundAnnouncementError("SSE index returned a different fund")
                if row["URL"] in seen_urls:
                    raise FundAnnouncementError("SSE repeated a page or document")
                seen_urls.add(row["URL"])
                rows.append(row)
            if len(rows) == total:
                return rows
            if not batch:
                raise FundAnnouncementError("SSE index ended before the declared total")
        raise FundAnnouncementError("SSE index exceeds the pagination limit")


class CninfoFundAnnouncementProvider:
    """One fund identity/pagination adapter for research and report consumers."""

    DIRECTORY_URL = "https://www.cninfo.com.cn/new/data/fund_stock.json"
    QUERY_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
    STATIC_ROOT = "https://static.cninfo.com.cn/"

    # User-approved 2026-12-01 acquisition budget: bound recursive date queries
    # when the unfiltered fund API ignores pageNum. Exhaustion fails the whole
    # fund explicitly; it never turns a partial directory into success.
    MAX_WINDOW_REQUESTS = 200

    def __init__(self, *, http, timeout: float = 45, max_pages: int = 100):
        self.http, self.timeout, self.max_pages = http, timeout, max_pages
        self.headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://www.cninfo.com.cn/",
        }

    def fetch(
        self, code: str, start: date, end: date, *, category: str = ""
    ) -> list[dict]:
        response = self.http.get(
            self.DIRECTORY_URL, headers=self.headers, timeout=self.timeout
        )
        response.raise_for_status()
        directory = response.json()
        if not isinstance(directory, dict) or not isinstance(
            directory.get("stockList"), list
        ):
            raise FundAnnouncementError("cninfo_fund_directory_invalid")
        identities = {
            str(row["orgId"])
            for row in directory["stockList"]
            if isinstance(row, dict)
            and str(row.get("code")) == code
            and row.get("orgId")
        }
        if len(identities) != 1:
            raise FundAnnouncementError("cninfo_fund_identity_missing_or_ambiguous")
        org = identities.pop()
        if not category:
            return self._fetch_windows(code, org, start, end)
        records, seen, expected_total = [], set(), None
        for page in range(1, self.max_pages + 1):
            response, payload = self._query(code, org, start, end, category, page)
            total, batch = (
                payload.get("totalAnnouncement"),
                payload.get("announcements"),
            )
            if batch is None and total == 0 and payload.get("hasMore") is False:
                batch = []
            if (
                type(total) is not int
                or total < 0
                or not isinstance(batch, list)
                or (expected_total is not None and total != expected_total)
                or len(records) + len(batch) > total
                or len(batch) > 50
                or (not batch and len(records) < total)
                or payload.get("hasMore") is not (len(records) + len(batch) < total)
            ):
                raise FundAnnouncementError("cninfo_fund_pagination_invalid")
            expected_total = total
            records.extend(self._parse_rows(code, start, end, response, batch, seen))
            if len(records) == total:
                return sorted(
                    records, key=lambda r: (r["date"], r["url"]), reverse=True
                )
        raise FundAnnouncementError("cninfo_fund_pagination_limit_exceeded")

    def _query(self, code, org, start, end, category, page=1):
        response = self.http.post(
            self.QUERY_URL,
            data={
                "pageNum": page,
                "pageSize": 50,
                "column": "fund",
                "tabName": "fulltext",
                "stock": f"{code},{org}",
                "searchkey": "",
                "category": category,
                "seDate": f"{start.isoformat()}~{end.isoformat()}",
                "sortName": "",
                "sortType": "",
                "isHLtitle": "false",
            },
            headers=self.headers,
            timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise FundAnnouncementError("cninfo_fund_directory_invalid")
        return response, payload

    def _parse_rows(self, code, start, end, response, batch, seen):
        records = []
        digest = hashlib.sha256(response.content).hexdigest()
        for row in batch:
            if not isinstance(row, dict) or str(row.get("secCode")) != code:
                raise FundAnnouncementError("cninfo_fund_directory_identity_mismatch")
            title = re.sub(
                r"<[^>]*>", "", str(row.get("announcementTitle", ""))
            ).strip()
            adjunct = row.get("adjunctUrl")
            url = urljoin(self.STATIC_ROOT, str(adjunct or ""))
            parsed = urlsplit(url)
            if (
                not title
                or not adjunct
                or url in seen
                or parsed.scheme != "https"
                or parsed.hostname != "static.cninfo.com.cn"
                or parsed.username
                or parsed.password
                or parsed.port not in (None, 443)
                or not parsed.path.lower().endswith(".pdf")
            ):
                raise FundAnnouncementError(
                    "cninfo_fund_directory_repeated_or_invalid_url"
                )
            timestamp = row.get("announcementTime")
            if type(timestamp) not in (int, float):
                raise FundAnnouncementError("cninfo_fund_publication_time_missing")
            published = datetime.fromtimestamp(
                timestamp / 1000, ZoneInfo("Asia/Shanghai")
            )
            if not start <= published.date() <= end:
                raise FundAnnouncementError("cninfo_fund_publication_outside_window")
            seen.add(url)
            records.append(
                {
                    "stock_code": code,
                    "exchange": "cninfo",
                    "title": title,
                    "date": published.date().isoformat(),
                    "published_at": published.isoformat(),
                    "url": url,
                    "type": row.get("announcementType", ""),
                    "announcement_id": str(row.get("announcementId") or url),
                    "source_sha256": digest,
                    "official_directory_row": row,
                }
            )
        return records

    def _fetch_windows(self, code, org, start, end):
        if start > end:
            raise FundAnnouncementError("cninfo_fund_window_invalid")
        records = {}
        requests = 0

        def collect(left, right):
            nonlocal requests
            if requests >= self.MAX_WINDOW_REQUESTS:
                raise FundAnnouncementError("cninfo_fund_window_request_limit_exceeded")
            response, payload = self._query(code, org, left, right, "")
            requests += 1
            total = payload.get("totalAnnouncement")
            batch = payload.get("announcements")
            more = payload.get("hasMore")
            if batch is None and total == 0 and more is False:
                batch = []
            if (
                type(total) is not int
                or total < 0
                or not isinstance(batch, list)
                or type(more) is not bool
                or len(batch) > total
                or len(batch) > 50
            ):
                raise FundAnnouncementError("cninfo_fund_pagination_invalid")
            # Validate even incomplete parent rows before discarding the parent.
            # A fresh set rejects duplicates within a page, while completed
            # slices are deduplicated by URL only after their own row counts pass.
            rows = self._parse_rows(code, left, right, response, batch, set())
            if total > len(batch) or more:
                if left == right:
                    raise FundAnnouncementError("cninfo_fund_window_exceeds_page")
                middle = left + (right - left) // 2
                child_total = collect(left, middle) + collect(
                    middle + timedelta(days=1), right
                )
                if child_total != total:
                    raise FundAnnouncementError("cninfo_fund_window_total_changed")
                return child_total
            for row in rows:
                records.setdefault(row["url"], row)
            # Count raw complete rows before URL dedup, so a repeated URL in
            # distinct slices does not create a false parent/child mismatch.
            return len(rows)

        collect(start, end)
        return sorted(
            records.values(), key=lambda r: (r["date"], r["url"]), reverse=True
        )
