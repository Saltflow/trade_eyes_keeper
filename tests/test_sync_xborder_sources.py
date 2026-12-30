"""Public-source transport does not accept user data or rewrite timestamps."""

import gzip
import hashlib
import json
from datetime import datetime, timedelta, timezone
from io import BytesIO

import pytest

from scripts.sync_xborder_sources import receive, validate


def fixture(now, host="query1.finance.yahoo.com", *, url=None):
    url = url or f"https://{host}/v8/finance/chart/510300.SS"
    name = hashlib.sha256((url + "?{}").encode()).hexdigest()[:24] + ".cache.json"
    meta = {
        "url": url,
        "params": {},
        "retrieved_at": now.isoformat(),
        "status": 200,
        "ttl_seconds": 900,
        "schema_version": 2,
        "bytes": 2,
        "sha256": hashlib.sha256(b"{}").hexdigest(),
    }
    return name, json.dumps({"meta": meta, "payload": {}}).encode()


def transfer(root, name, body):
    receive(BytesIO(gzip.compress(name.encode() + b"\t" + body + b"\n")), root)


def test_public_transfer_preserves_bytes_and_newer_observation(tmp_path):
    now = datetime.now(timezone.utc)
    name, body = fixture(now)
    transfer(tmp_path, name, body)
    transfer(tmp_path, *fixture(now - timedelta(minutes=2)))
    assert (tmp_path / name).read_bytes() == body


def test_reject_untrusted_expired_tampered_or_traversal(tmp_path):
    now = datetime.now(timezone.utc)
    name, body = fixture(now)
    for key, invalid in (
        fixture(now, "example.org"),
        fixture(now - timedelta(minutes=15)),
        fixture(now + timedelta(minutes=1)),
        ("../" + name, body),
        (name, body.replace(b'"payload": {}', b'"payload": 55')),
    ):
        with pytest.raises(ValueError):
            validate(key, invalid, now)
    assert not list(tmp_path.iterdir())


def test_only_public_quote_endpoints_with_original_lifetime(tmp_path):
    from src.ah_quotes import EAST_HISTORY, KLINE

    now = datetime.now(timezone.utc)
    for url in (KLINE, EAST_HISTORY):
        name, body = fixture(now, url=url)
        transfer(tmp_path, name, body)
        assert (tmp_path / name).read_bytes() == body
        for bad in (url + "/account", url + "?token=secret"):
            with pytest.raises(ValueError):
                validate(*fixture(now, url=bad), now)
        with pytest.raises(ValueError):
            validate(*fixture(now - timedelta(minutes=15), url=url), now)


def test_cict_transport_only_accepts_two_public_pages():
    now = datetime.now(timezone.utc)
    for path in ("newsroom.html", "distribution_history.html", "account"):
        name, body = fixture(now, url=f"https://investor.cict.com.sg/{path}")
        body = body.replace(b'"ttl_seconds": 900', b'"ttl_seconds": 3600')
        if path == "account":
            with pytest.raises(ValueError):
                validate(name, body, now)
        else:
            assert validate(name, body, now) == now
