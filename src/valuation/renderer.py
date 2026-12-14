"""Trusted HTML only. No script, navigation, remote asset or user-selected path."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

from . import charts
from .research_layout import html
from .runner import _terminate_tree, check_budget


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
        view["identity"]["symbol"] not in page.extract_text() for page in pdf.pages
    ):
        raise RuntimeError("pdf_footer_missing")
    if (
        sys.platform == "linux"
        and (pdf.metadata or {}).get("/Keywords") != view["snapshot_id"]
    ):
        raise RuntimeError("pdf_snapshot_mismatch")
    if not _has_embedded_fonts(pdf):
        raise RuntimeError("pdf_fonts_missing")
