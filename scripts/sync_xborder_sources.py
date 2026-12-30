"""Manual transfer of verified public XBorder HTTP receipts. No valuation jobs."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "data/runtime/valuation/cache"
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from src.ah_quotes import EAST_HISTORY, KLINE, QUOTE_TTL

# Only the two public OHLC endpoints are eligible on these hosts.
QUOTE_ENDPOINTS = {urlsplit(url).netloc: url for url in (EAST_HISTORY, KLINE)}
PUBLIC_TTL = {
    **dict.fromkeys(QUOTE_ENDPOINTS, QUOTE_TTL),
    "query1.finance.yahoo.com": QUOTE_TTL,
    "investor.cict.com.sg": 3600,
    "stockanalysis.com": 86400,
    "data.sec.gov": 86400,
    "www.sec.gov": 86400,
    "www1.hkexnews.hk": 86400,
    "www.hkexnews.hk": 86400,
    "www.1823.gov.hk": 86400,
    "datacenter.eastmoney.com": 86400,
    "push2.eastmoney.com": 900,
    "fundmobapi.eastmoney.com": 3600,
}
# Bound one transport record, including base64 encoded public PDFs.
MAX_RECORD = 32 * 1024 * 1024


def validate(name: str, body: bytes, now: datetime) -> datetime:
    if len(body) > MAX_RECORD or not re.fullmatch(
        r"[a-f0-9]{24}(?:-text|-share-raw)?\.cache\.json", name
    ):
        raise ValueError("invalid cache file")
    item = json.loads(body)
    if set(item) != {"payload", "meta"}:
        raise ValueError("invalid source envelope")
    meta = item["meta"]
    url = urlsplit(meta["url"])
    params = meta["params"]
    if (
        url.scheme != "https"
        or url.netloc not in PUBLIC_TTL
        or QUOTE_ENDPOINTS.get(url.netloc, meta["url"]) != meta["url"]
        or (
            url.netloc == "investor.cict.com.sg"
            and (
                url.path not in ("/newsroom.html", "/distribution_history.html")
                or params
            )
        )
        or url.query
        or url.fragment
        or not isinstance(params, dict)
        or any(
            re.search(
                "token|secret|password|authorization|cookie|api.?key", k, re.IGNORECASE
            )
            for k in params
        )
        or meta["status"] != 200
        or meta["schema_version"] != 2
        or meta.get("stale")
        or meta.get("refresh_failed")
        or meta["ttl_seconds"] != PUBLIC_TTL[url.netloc]
    ):
        raise ValueError("unsupported public source")
    raw = meta["url"] + "?" + json.dumps(params, sort_keys=True, ensure_ascii=False)
    payload = json.dumps(
        item["payload"], ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()
    if (
        hashlib.sha256(raw.encode()).hexdigest()[:24] != name[:24]
        or hashlib.sha256(payload).hexdigest() != meta["sha256"]
        or len(payload) != meta["bytes"]
    ):
        raise ValueError("source hash mismatch")
    stamp = datetime.fromisoformat(meta["retrieved_at"].replace("Z", "+00:00"))
    if not 0 <= (now - stamp).total_seconds() < meta["ttl_seconds"]:
        raise ValueError("expired or future source")
    return stamp


def receive(stream, dest: Path = DEST) -> None:
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    if dest.resolve() != dest.absolute():
        raise ValueError("unexpected cache location")
    written = skipped = 0
    with gzip.GzipFile(fileobj=stream, mode="rb") as source:
        while line := source.readline(MAX_RECORD + 80):
            if not line.endswith(b"\n"):
                raise ValueError("incomplete source")
            name, body = line[:-1].split(b"\t", 1)
            name = name.decode("ascii")
            now = datetime.now(timezone.utc)
            stamp = validate(name, body, now)
            path = dest / name
            if path.is_symlink():
                raise ValueError("unexpected cache link")
            if path.exists():
                old = json.loads(path.read_bytes())["meta"]
                previous = datetime.fromisoformat(
                    old["retrieved_at"].replace("Z", "+00:00")
                )
                if previous >= stamp:
                    skipped += 1
                    continue
            with tempfile.NamedTemporaryFile(dir=dest, delete=False) as out:
                out.write(body)
            try:
                os.replace(out.name, path)
            finally:
                Path(out.name).unlink(missing_ok=True)
            written += 1
    print(json.dumps({"installed": written, "already_current": skipped}))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, help="dedicated XBorder source cache")
    parser.add_argument("--engine", type=Path, help="trusted XBorder engine directory")
    parser.add_argument(
        "--chart", action="append", default=[], help="explicit Yahoo listing"
    )
    parser.add_argument(
        "--apply", action="store_true", help="transfer fresh files over SSH"
    )
    parser.add_argument("--receive", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.receive:
        return receive(sys.stdin.buffer)
    if args.cache is None:
        parser.error("--cache is required")
    if args.chart:
        if not args.engine or not (args.engine / "xborder/__main__.py").is_file():
            parser.error("--chart needs a trusted --engine path")
        sys.path.insert(0, str(args.engine.resolve()))
        from xborder.cache import Cache
        from xborder.providers.yahoo import YahooProvider

        provider = YahooProvider(Cache(root=args.cache, force=True, allow_stale=False))
        for symbol in dict.fromkeys(args.chart):
            if not re.fullmatch(r"[A-Z0-9.^=-]{1,24}", symbol):
                parser.error("invalid chart symbol")
            chart = provider.chart(symbol)
            print(symbol, chart.current_date.isoformat())
    accepted = rejected = 0
    with tempfile.TemporaryFile() as buf:
        with gzip.GzipFile(fileobj=buf, mode="wb") as sink:
            for path in sorted(args.cache.glob("*.cache.json")):
                try:
                    if (
                        path.is_symlink()
                        or not path.is_file()
                        or path.stat().st_size > MAX_RECORD
                    ):
                        raise ValueError
                    body = path.read_bytes()
                    if b"\n" in body:
                        raise ValueError
                    validate(path.name, body, datetime.now(timezone.utc))
                except (ValueError, KeyError, TypeError, OSError):
                    rejected += 1
                    continue
                sink.write(path.name.encode("ascii") + b"\t" + body + b"\n")
                accepted += 1
        print(json.dumps({"eligible": accepted, "invalid_or_expired": rejected}))
        if not accepted:
            raise SystemExit("no fresh public responses")
        if args.apply:
            sys.path.insert(0, str(ROOT))
            import ci_cd_deploy as deploy

            buf.seek(0)
            subprocess.run(
                [
                    "ssh",
                    "-i",
                    deploy._get_ssh_key(),
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "StrictHostKeyChecking=yes",
                    "-o",
                    "ConnectTimeout=20",
                    f"{deploy.REMOTE_SSH_USER}@{deploy.REMOTE_HOST}",
                    "cd "
                    + shlex.quote(deploy.REMOTE_DIR)
                    + " && python3 -B scripts/sync_xborder_sources.py --receive",
                ],
                stdin=buf,
                check=True,
            )


if __name__ == "__main__":
    main()
