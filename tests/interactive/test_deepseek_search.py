"""The shared data transport retains its guards after Bot search retirement."""

import json
import threading
import time
from unittest.mock import Mock

import pytest

from src.data_hub import public_web
from src.shared_contracts import AuthorityRef


@pytest.fixture
def authority(tmp_path):
    return AuthorityRef(tmp_path / "authority", isolated=True)


@pytest.fixture
def transport(monkeypatch):
    response = Mock(status_code=200, headers={})
    response.iter_content.return_value = [
        json.dumps(
            {
                "results": [
                    {
                        "title": "Original source",
                        "url": "https://example.org/report",
                        "snippet": "Evidence discovery",
                        "summary": "Unverified provider summary",
                    }
                ]
            }
        ).encode(),
        b"",
    ]
    client = Mock()
    client.post.return_value = response
    monkeypatch.setattr(public_web, "AuthorityHTTP", Mock(return_value=client))
    return client, response


def acquire(authority, *, query="IFRS 18", api_key="fixture-secret", limit=5):
    return public_web.search_public(
        query,
        authority,
        api_key=api_key,
        limit=limit,
        deadline=time.monotonic() + 10,
        cancel=threading.Event(),
    )


def test_api_auth_and_discovery_only(authority, transport):
    raw, metadata = acquire(authority)
    client, response = transport
    assert metadata["provider"] == "deepseek"
    args, options = client.post.call_args
    assert args == ("https://api.deepseek.com/v1/tools/search",)
    assert options["json"] == {"query": "IFRS 18", "count": 5, "need_content": False}
    assert options["headers"] == {
        "Authorization": "Bearer fixture-secret",
        "Accept-Encoding": "identity",
    }
    response.close.assert_called_once()
    client.close.assert_called_once()
    results = public_web.search_results(raw)
    assert results[0]["status"] == "discovery_only_not_primary_evidence"
    assert "fixture-secret" not in json.dumps(metadata)
    assert "fixture-secret" not in json.dumps(results)


@pytest.mark.parametrize("status", [401, 402, 403, 429, 500, 504, 302])
def test_http_failure_never_retries_or_leaks_provider_body(
    authority, transport, status
):
    client, response = transport
    response.status_code = status
    response.text = "fixture-secret"
    with pytest.raises(ValueError, match=f"deepseek_search_http_{status}") as failure:
        acquire(authority)
    assert "fixture-secret" not in str(failure.value)
    client.close.assert_called_once()
    response.close.assert_called_once()
    client.post.assert_called_once()
    response.iter_content.assert_not_called()


@pytest.mark.parametrize("raw", [b"<html>shell</html>", b"{}", b'{"results": null}'])
def test_malformed_success_is_not_claimed_empty(raw):
    with pytest.raises(ValueError, match="deepseek_search_invalid"):
        public_web.search_results(raw)


def test_valid_empty_response_returns_no_discoveries():
    assert public_web.search_results(b'{"results": []}') == []


def test_missing_key_stopped_and_oversize_never_pretend_success(authority, transport):
    client, response = transport
    with pytest.raises(ValueError, match="deepseek_search_api_key_missing"):
        acquire(authority, api_key="")
    client.post.assert_not_called()
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(TimeoutError):
        public_web.search_public(
            "query",
            authority,
            api_key="fixture",
            deadline=time.monotonic() + 10,
            cancel=cancel,
        )
    client.post.assert_not_called()
    response.iter_content.return_value = [b"x" * (2 * 1024 * 1024 + 1)]
    with pytest.raises(ValueError, match="search_response_size_limit"):
        acquire(authority)


@pytest.mark.parametrize(
    "query,limit", [("x" * 129, 5), ("", 5), ("ok", True), ("ok", 9)]
)
def test_contract_limits_reject_before_transport(authority, transport, query, limit):
    with pytest.raises(ValueError):
        acquire(authority, query=query, limit=limit)
    transport[0].post.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org",
        "https://user:pass@example.org",
        "https://example.org:444/a",
        "https://example.org/\nheader",
    ],
)
def test_invalid_source_url_rejected_before_fetch(url, monkeypatch):
    lookup = Mock(side_effect=AssertionError("address resolution was unexpected"))
    monkeypatch.setattr(public_web.socket, "getaddrinfo", lookup)
    with pytest.raises(ValueError, match="public_https_source_required"):
        public_web.public_address(url)
    lookup.assert_not_called()


def test_json_parse_failure_is_retained_without_implicit_retry(tmp_path):
    from src.data_hub.parsing import ParsedCache, ParsedCacheError

    source = tmp_path / "invalid.json"
    source.write_bytes(b"not json")
    cache = ParsedCache(tmp_path / "parse")
    with pytest.raises(ValueError):
        cache.read(source, content_type="application/json")
    with pytest.raises(ParsedCacheError, match="parse_attempt_not_retried:failed"):
        cache.read(source, content_type="application/json")
    source.write_bytes(b'{"results": []}')
    parsed = cache.read(source, content_type="application/json")
    assert not parsed["cache_hit"]
    assert cache.read(source, content_type="application/json")["cache_hit"]


@pytest.mark.parametrize("error_kind", ["timeout", "protocol"])
def test_raw_transport_failure_is_sanitized(authority, transport, error_kind):
    from urllib3.exceptions import ProtocolError, ReadTimeoutError

    error = (
        ReadTimeoutError(None, None, "fixture-secret")
        if error_kind == "timeout"
        else ProtocolError("fixture-secret")
    )
    transport[1].iter_content.side_effect = error
    with pytest.raises(TimeoutError, match="deepseek_search_transport_failed") as failure:
        acquire(authority)
    assert "fixture-secret" not in str(failure.value)
    transport[0].post.assert_called_once()
    transport[1].close.assert_called_once()


def test_encoded_response_is_rejected_before_read(authority, transport):
    transport[1].headers = {"Content-Encoding": "gzip"}
    with pytest.raises(ValueError, match="search_encoded_body_not_supported"):
        acquire(authority)
    transport[1].iter_content.assert_not_called()


@pytest.mark.parametrize("stop", ["deadline", "cancel"])
def test_slow_stream_stops_between_available_bytes(
    authority, transport, monkeypatch, stop
):
    from io import BytesIO

    from requests import Response
    from urllib3.response import HTTPResponse

    moment = [0]
    cancel = threading.Event()

    class SlowStream(BytesIO):
        reads = 0

        def read(self, size=-1):
            self.reads += 1
            moment[0] += 1
            if stop == "cancel":
                cancel.set()
            return super().read(min(size, 1))

    stream = SlowStream(b'{"results": []}')
    transport[1].raw = HTTPResponse(body=stream, preload_content=False)
    actual = Response()
    actual.raw = transport[1].raw
    transport[1].iter_content.side_effect = actual.iter_content
    monkeypatch.setattr(public_web.time, "monotonic", lambda: moment[0])
    with pytest.raises(TimeoutError, match="search_request_stopped"):
        public_web.search_public(
            "query", authority, api_key="fixture", deadline=2, cancel=cancel
        )
    assert stream.reads == (2 if stop == "deadline" else 1)
    transport[1].close.assert_called_once()
    transport[0].close.assert_called_once()
