"""Exact 2026-12-13 Windows receipt and three UTF-8 files per 1.7.2 export."""

import gzip
import json
from pathlib import Path

from src.valuation.contracts import ARTIFACTS


def capture(symbol: str) -> dict:
    file = Path(__file__).parent / "funds" / f"{symbol}.json.gz"
    return json.loads(gzip.decompress(file.read_bytes()))


def unpack(folder: Path, symbol: str) -> dict:
    data = capture(symbol)
    folder.mkdir()
    for name in ARTIFACTS.values():
        (folder / name).write_bytes(data["files"][name].encode())
    return data["receipt"]
