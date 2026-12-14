"""Authenticated report submission and receipts over the existing report runtime."""

from __future__ import annotations

import re
import sqlite3
import stat
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from ...core import report_execution
from ...core.execution import get_runtime
from ...data.dataset_catalog import (
    DatasetCatalog,
    _checked_file,
    _sha256,
    eligibility_reason,
)
from .data_tools import MAX_BYTES, _safe, paginate_rows

def _safe_path(path: Path, root: Path, *, regular: bool = False) -> Path:
    """Reject symlink/junction escapes, including links in ancestor directories."""
    root = root.absolute()
    path = path.absolute()
    try:
        path.relative_to(root)
        path.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError("report path escapes its managed root") from exc
    for item in (path, *path.parents):
        if item.is_symlink() or (
            item.exists() and getattr(item.lstat(), "st_file_attributes", 0) & 0x400
        ):
            raise ValueError("report paths cannot use symbolic links or junctions")
        if item == root:
            break
    if regular and (not path.is_file() or not stat.S_ISREG(path.stat().st_mode)):
        raise ValueError("report input/artifact must be a regular file")
    return path


# Interactive local parsing budget, not a financial/model policy. Refuse (never
# clip) PDFs above 200 pages or this text bound. Parsed JSON keeps text twice;
# 16 bytes per character leaves room for JSON escaping and page metadata within
# the existing 8 MiB reader limit. Limits are returned by the explicit tool.
ATTACHMENT_MAX_PAGES = 200
ATTACHMENT_MAX_TEXT_CHARS = MAX_BYTES // 16


class ReportTools:
    """Bind trusted identity once; model arguments cannot select another owner."""

    def __init__(
        self,
        config,
        *,
        owner,
        chat_id,
        runtime=None,
        config_path=report_execution.DEFAULT_CONFIG_PATH,
    ):
        if not isinstance(owner, str) or not owner.strip():
            raise PermissionError("报告操作缺少认证用户")
        if not isinstance(chat_id, str) or not chat_id.strip():
            raise PermissionError("报告操作缺少认证会话")
        self.config = config
        self.owner = owner
        self.chat_id = chat_id
        self.runtime = runtime or get_runtime(report_execution.runtime_path(config))
        self.config_path = config_path
        config_directory = Path(config_path).resolve().parent
        self.root = (
            config_directory.parent
            if config_directory.name == "config"
            else config_directory
        )

    def _owned(self, run):
        if not run or run.get("job_id") not in report_execution.REPORT_JOB_IDS.values():
            return False
        payload = run.get("payload")
        if not isinstance(payload, dict):
            return False
        snapshot = payload.get("config_snapshot")
        if not isinstance(snapshot, dict):
            return False
        bindings = [
            snapshot[key]
            for key in ("_report_context", "_trigger_context")
            if key in snapshot
        ]
        # Unbound historical/CLI runs are not public. Conflicting bindings fail closed.
        return bool(bindings) and all(
            isinstance(binding, dict)
            and binding.get("owner") == self.owner
            and binding.get("chat_id") == self.chat_id
            for binding in bindings
        )

    def _project(self, run, *, include_archives=True):
        projected = _safe(
            {
                "run_id": run["id"],
                "report_type": run["job_id"].removeprefix("reports."),
                **{
                    key: run.get(key)
                    for key in (
                        "request_id",
                        "status",
                        "created",
                        "updated",
                        "started",
                        "finished",
                        "stage",
                        "reason",
                        "result",
                    )
                },
            }
        )
        if include_archives:
            archives, gaps = self._archives(run)
            projected["archives"] = _safe(archives)
            projected["coverage_gaps"] = gaps
        return projected

    def _archives(self, run):
        """Index only explicit, existing report artifacts within catalog policy."""
        result = run.get("result")
        candidates, gaps, attachment_metadata = [], [], {}

        def collect(value, evidence, *, artifacts=False, depth=0, digest=None):
            if depth > 8 or len(candidates) >= 100:
                gaps.append("archive_reference_scan_limit")
                return
            if isinstance(value, str):
                if (
                    value
                    and (artifacts or evidence.endswith(".archive"))
                    and (
                        not artifacts
                        or Path(value).suffix.lower()
                        in {
                            ".html",
                            ".htm",
                            ".pdf",
                            ".txt",
                            ".md",
                            ".json",
                            ".csv",
                            ".xlsx",
                            ".png",
                            ".jpg",
                            ".jpeg",
                            ".svg",
                        }
                    )
                ):
                    candidates.append((value, evidence, digest))
            elif isinstance(value, list):
                for index, child in enumerate(value[:100]):
                    collect(
                        child,
                        f"{evidence}[{index}]",
                        artifacts=artifacts,
                        depth=depth + 1,
                        digest=digest,
                    )
                if len(value) > 100:
                    gaps.append("archive_reference_scan_limit")
            elif isinstance(value, dict):
                if value.get("archive_status") == "failed":
                    gaps.append("email_attachment_archive_failed")
                if ".attachments[" in evidence:
                    attachment_metadata[evidence + ".archive"] = {
                        key: value.get(key)
                        for key in (
                            "filename",
                            "content_type",
                            "bytes",
                            "archive_status",
                        )
                    }
                for key, child in value.items():
                    if (
                        artifacts
                        and key not in {"log", "receipt", "data_readiness", "sha256"}
                        and not key.endswith("_sha256")
                    ):
                        collect(
                            child,
                            f"{evidence}.{key}",
                            artifacts=True,
                            depth=depth + 1,
                            digest=value.get(key + "_sha256") or value.get("sha256"),
                        )
                    elif not artifacts and key in {"archive", "pieces", "attachments"}:
                        collect(
                            child,
                            f"{evidence}.{key}",
                            depth=depth + 1,
                            digest=value.get("archive_sha256")
                            if key == "archive"
                            else None,
                        )

        if isinstance(result, dict):
            collect(result.get("artifacts"), "result.artifacts", artifacts=True)
            deliveries = result.get("deliveries")
            if isinstance(deliveries, dict):
                collect(deliveries.get("email"), "result.deliveries.email")
        if not candidates:
            return [], list(dict.fromkeys([*gaps, "archive_reference_missing"]))

        trusted = [
            self.root / value
            for value in ("data/email_archive", "reports", "output", "outputs")
        ]
        configured = (self.config.get("email") or {}).get("archive_dir")
        if isinstance(configured, str) and configured:
            directory = Path(configured)
            trusted.append(
                directory if directory.is_absolute() else self.root / directory
            )
        attachment_roots = [self.root / "data/email_archive/.attachments"]
        if isinstance(configured, str) and configured:
            directory = Path(configured)
            attachment_roots.append(
                (directory if directory.is_absolute() else self.root / directory)
                / ".attachments"
            )
        catalog, archives, seen = None, [], set()
        for value, evidence, expected_hash in candidates:
            path = Path(value)
            if ".." in path.parts:
                gaps.append("archive_path_traversal")
                continue
            path = path if path.is_absolute() else self.root / path
            try:
                relative = path.relative_to(self.root).as_posix()
            except ValueError:
                gaps.append("archive_outside_project")
                continue
            if relative in seen:
                continue
            if not any(path.is_relative_to(base) for base in trusted):
                gaps.append("archive_outside_trusted_roots")
                continue
            private_attachment = evidence in attachment_metadata
            if private_attachment and path.parent not in attachment_roots:
                gaps.append("attachment_outside_private_archive")
                continue
            if not private_attachment and eligibility_reason(relative):
                gaps.append("archive_outside_catalog_policy")
                continue
            try:
                if private_attachment:


                    checked = _safe_path(path, self.root, regular=True)
                    if checked.stat().st_nlink != 1:
                        raise ValueError("linked_attachment_file")
                else:
                    checked = _checked_file(self.root, relative)
                if not isinstance(expected_hash, str) or not re.fullmatch(
                    r"[0-9a-f]{64}", expected_hash
                ):
                    gaps.append("archive_version_unverified")
                    continue
                if _sha256(checked) != expected_hash:
                    gaps.append("archive_content_changed")
                    continue
                seen.add(relative)
                if private_attachment:
                    archives.append(
                        {
                            "data_id": f"report_artifact:{run['id']}:{expected_hash}",
                            "source": relative,
                            "sha256": expected_hash,
                            "product": "email_attachment",
                            "evidence": evidence,
                            **attachment_metadata[evidence],
                        }
                    )
                    continue
                catalog = catalog or DatasetCatalog(self.root)
                indexed = catalog.index_paths([relative])["files"][0]
                if not indexed.get("file_id"):
                    gaps.append("archive_registration_failed")
                    continue
                # Re-check the exact bytes and path after registration.
                _, metadata = catalog.resolve_file(indexed["file_id"])
                if metadata["sha256"] != expected_hash:
                    gaps.append("archive_content_changed")
                    continue
                archives.append(
                    {
                        "data_id": indexed["file_id"],
                        "source": relative,
                        "sha256": metadata["sha256"],
                        "product": "archived_artifact",
                        "evidence": evidence,
                    }
                )
            except FileNotFoundError:
                gaps.append("archive_file_missing")
            except (OSError, ValueError, sqlite3.Error):
                gaps.append("archive_unavailable_or_unsafe")
        return archives, list(dict.fromkeys(gaps))

    def _attachment(self, data_id):
        """Resolve only receipt-pinned bytes after authenticating this caller."""


        match = re.fullmatch(r"report_artifact:([^:]{1,128}):([0-9a-f]{64})", data_id)
        if match is None:
            raise ValueError("invalid_report_artifact_id")
        run = self.runtime.store.get(match[1])
        if not self._owned(run):
            raise PermissionError("报告附件不属于当前用户和会话")
        archives, gaps = self._archives(run)
        linked = next((item for item in archives if item["data_id"] == data_id), None)
        if linked is None:
            raise ValueError("report_attachment_unavailable:" + ",".join(gaps))
        path = _safe_path(self.root / linked["source"], self.root, regular=True)
        if path.stat().st_nlink != 1 or path.stat().st_size > MAX_BYTES:
            raise ValueError("report_attachment_unsafe_or_too_large")
        if _sha256(path) != linked["sha256"]:
            raise ValueError("report_attachment_content_changed")
        return path, linked

    def _attachment_cache(self, path, digest):
        from ...data_hub.parsing import ParsedCache
        from ...data_hub.pdf import read_pdf_material


        # Reuse the existing content-addressed parser inside the private archive.
        # Never register the attachment or its text in the public material store.
        directory = _safe_path(path.parent / ".parsed", self.root)
        # This private cache has no migration history. The shared parser's
        # legacy indirections would bypass the checked private directory.
        for marker in (
            directory / "shared_parse_ref.json",
            directory / "legacy_roots.json",
            directory / digest / "parsed.ref.json",
        ):
            if marker.exists() or marker.is_symlink():
                raise ValueError("report_attachment_cache_redirect_forbidden")
        for candidate in (
            directory / digest / "parsed.json",
            directory / digest / "parse_attempt.json",
            directory / "locks" / f"{digest}.lock",
        ):
            _safe_path(candidate, self.root)
            if candidate.exists() and candidate.stat().st_nlink != 1:
                raise ValueError("report_attachment_cache_unsafe")
        return ParsedCache(
            directory,
            pdf_reader=partial(
                read_pdf_material,
                render_images=False,
                max_pages=ATTACHMENT_MAX_PAGES,
                max_chars=ATTACHMENT_MAX_TEXT_CHARS,
            ),
        )

    def parse_artifact(self, data_id):
        """Explicit local text extraction; no network, model, OCR or delivery."""
        path, linked = self._attachment(data_id)
        if (
            linked.get("content_type") != "application/pdf"
            and path.suffix.lower() != ".pdf"
        ):
            raise ValueError("report_attachment_parse_requires_pdf")
        cache = self._attachment_cache(path, linked["sha256"])
        parsed = cache.read(path, content_type="application/pdf")
        if parsed["sha256"] != linked["sha256"]:
            raise ValueError("report_attachment_content_changed")
        # Reauthenticate and verify the immutable receipt after native parsing.
        self._attachment(data_id)
        result = self.read_artifact(data_id, limit=1)
        return {
            **linked,
            "parse_status": "complete",
            "text_available": any(
                text.strip() for text in parsed.get("page_texts", {}).values()
            ),
            "pages": parsed["pages"],
            "cache_hit": parsed["cache_hit"],
            "coverage_gaps": result.get("coverage_gaps", []),
            "ocr_performed": False,
            "limits": {
                "max_bytes": MAX_BYTES,
                "max_pages": ATTACHMENT_MAX_PAGES,
                "max_text_chars": ATTACHMENT_MAX_TEXT_CHARS,
            },
            "next_step": {"tool": "data_read", "data_id": data_id},
        }

    def read_artifact(self, data_id, **options):
        """Read an explicitly linked attachment only for this run's owner/chat."""
        from ...data.evidence_text import (
            cached_parse,
            parsed_projection,
            physical_text_lines,
        )
        from ...data_hub.materials import DataHub
        from ...platform_composition import authority_for
        from .data_tools import _read_evidence_rows, read_path


        path, linked = self._attachment(data_id)
        if (
            linked.get("content_type") == "application/pdf"
            or path.suffix.lower() == ".pdf"
        ):
            cache = self._attachment_cache(path, linked["sha256"])
            parsed = cached_parse(
                SimpleNamespace(parsed=cache), linked["sha256"], max_bytes=MAX_BYTES
            )
            if parsed is None:
                hub = DataHub(authority_for(self.root, self.config))
                parsed = cached_parse(hub, linked["sha256"], max_bytes=MAX_BYTES)
            if parsed is None:
                result = {
                    "available": False,
                    "items": [],
                    "coverage_gaps": ["existing_text_parse_unavailable"],
                    "notice": "PDF原件已归档，尚无文字解析；可显式调用report_attachment_parse后再读取。本次读取不会解析或OCR。",
                }
            else:
                text, basis, parse_gaps = parsed_projection(parsed, max_chars=MAX_BYTES)
                result = _read_evidence_rows(
                    physical_text_lines(text),
                    {"line_basis": basis},
                    parse_gaps,
                    **options,
                )
        else:
            result = read_path(path, **options)
        checked = _safe_path(path, self.root, regular=True)
        if checked.stat().st_nlink != 1 or _sha256(checked) != linked["sha256"]:
            raise ValueError("report_attachment_content_changed")
        return _safe({**result, **linked})

    def submit(
        self,
        *,
        request_id,
        kind="daily",
        report_id="morning_snapshot",
        force=False,
        source="bot",
    ):
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("报告请求必须使用认证事件或已确认提案的稳定 request_id")
        if kind not in {"daily", "brief"} or report_id not in {
            "morning_snapshot",
            "afternoon_snapshot",
        }:
            raise ValueError("invalid report kind or report_id")
        if type(force) is not bool:
            raise TypeError("force must be a boolean")
        config = {
            **self.config,
            "_report_context": {"owner": self.owner, "chat_id": self.chat_id},
        }
        run = report_execution.submit_report(
            config,
            kind=kind,
            report_id=report_id,
            force=force,
            source=source,
            request_id=request_id,
            config_path=self.config_path,
            runtime=self.runtime,
        )
        run_id = run if isinstance(run, str) else run["id"]
        return self.get(run_id)

    def get(self, run_id):
        run = self.runtime.store.get(run_id)
        if not self._owned(run):
            raise PermissionError("报告执行记录不可用或不属于当前认证用户和会话")
        return self._project(run)

    def for_request(self, kind, request_id):
        run = self.runtime.store.get_request(
            report_execution.REPORT_JOB_IDS[kind], request_id
        )
        if run is None:
            return None
        if not self._owned(run):
            raise PermissionError("报告请求不属于当前认证用户和会话")
        return self._project(run)

    def runs(
        self, *, report_type=None, status=None, limit=50, offset=0, scan_limit=1000
    ):
        if (
            report_type is not None
            and report_type not in report_execution.REPORT_JOB_IDS
        ):
            raise ValueError("report_type must be daily or brief")
        if type(scan_limit) is not int or not 1 <= scan_limit <= 9999:
            raise ValueError("scan_limit must be between 1 and 9999")
        rows, gaps = [], []
        kinds = (report_type,) if report_type else ("daily", "brief")
        for kind in kinds:
            runs = self.runtime.store.list_runs(
                job_id=report_execution.REPORT_JOB_IDS[kind],
                status=status,
                limit=scan_limit + 1,
            )
            if len(runs) > scan_limit:
                gaps.append(f"reports.{kind}:scan_limit_reached")
            rows.extend(run for run in runs[:scan_limit] if self._owned(run))
        rows.sort(key=lambda run: run["seq"], reverse=True)
        page = paginate_rows(
            (
                self._project(run, include_archives=offset <= index < offset + limit)
                for index, run in enumerate(rows)
            ),
            limit=limit,
            offset=offset,
        )
        return {
            **page,
            "source": "execution_store",
            "scope": "authenticated_owner_chat",
            "coverage_gaps": gaps,
        }
