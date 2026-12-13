"""Exact Windows XBorder 1.7.1 reference export for contract and Pi replays."""

import json
import shutil
from pathlib import Path

HERE = Path(__file__).parent


def receipt_data() -> dict:
    return json.loads((HERE / "reference_receipt.json").read_bytes())


def copy_reference(destination: Path) -> Path:
    folder = shutil.copytree(HERE / "reference", destination)
    # The Windows producer wrote CRLF JSON and LF Markdown. Restore the
    # original hashed bytes even after Git autocrlf or a Linux checkout.
    for file in folder.iterdir():
        data = file.read_bytes().replace(b"\r\n", b"\n")
        if file.name == "bundle.json":
            data = data.replace(b"\n", b"\r\n")
        file.write_bytes(data)
    return folder
