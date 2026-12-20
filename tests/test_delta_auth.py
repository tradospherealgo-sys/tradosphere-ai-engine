"""Mocked tests for the read-only authenticated Delta client. No real credentials."""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import logging
import os
import stat
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from app.config import Settings
from app.exchange import delta_auth
from app.exchange.delta_auth import (
    DeltaAuthClient,
    DeltaAuthRejectedError,
    DeltaAuthTimeoutError,
    DeltaAuthTransportError,
    DeltaCredentialsMissingError,
    build_query_string,
    generate_signature,
    serialize_body,
)

FAKE_KEY = "TESTKEY_not_real_123"
FAKE_SECRET = "TESTSECRET_not_real_456"


def _client(handler, *, time_fn=lambda: 1542110948.9, key=FAKE_KEY, secret=FAKE_SECRET):
    transport = httpx.MockTransport(handler)
    return DeltaAuthClient(
        SecretStr(key) if key is not None else None,
        SecretStr(secret) if secret is not None else None,
        client=httpx.AsyncClient(transport=transport),
        time_fn=time_fn,
    )


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"success": True, "result": [{"asset_symbol": "USD"}, {"asset_symbol": "BTC"}]})


# ---------- signature ----------
def test_signature_matches_independent_hmac_and_docs_example_string():
    msg = "GET1542110948/v2/orders?product_id=1&state=open"
    expected = hmac.new(b"s3cret", msg.encode(), hashlib.sha256).hexdigest()
    sig = generate_signature("s3cret", "get", "1542110948", "/v2/orders", "?product_id=1&state=open", "")
    assert sig == expected
    assert len(sig) == 64 and sig == sig.lower()


def test_signature_includes_body_and_utf8():
    body = serialize_body({"a": "é", "b": 1})
    assert body == '{"a":"é","b":1}'
    sig = generate_signature("k", "POST", "1", "/p", "", body)
    assert sig == hmac.new(b"k", ("POST1/p" + body).encode("utf-8"), hashlib.sha256).hexdigest()


def test_empty_body_and_query():
    assert serialize_body(None) == "" and serialize_body("") == ""
    assert build_query_string(None) == "" and build_query_string({}) == ""
    assert build_query_string({"a": None}) == ""


def test_query_canonicalization():
    assert build_query_string({"product_id": 1, "state": "open"}) == "?product_id=1&state=open"
    assert build_query_string({"q": "a b&c", "f": True}) == "?q=a+b%26c&f=true"


# ---------- request building ----------
def test_headers_timestamp_and_signed_query_equals_sent_query():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["req"] = request
        return _ok(request)

    c = _client(handler)
    url, headers, _ = c.build_signed_request("GET", "/v2/x", {"b": 2, "a": "x y"})
    assert headers["timestamp"] == "1542110948"  # integer seconds, truncated
    assert set(headers) >= {"api-key", "signature", "timestamp", "User-Agent"}
    assert headers["api-key"] == FAKE_KEY
    assert url == "https://api.india.delta.exchange/v2/x?b=2&a=x+y"
    expected = generate_signature(FAKE_SECRET, "GET", "1542110948", "/v2/x", "?b=2&a=x+y")
    assert headers["signature"] == expected


@pytest.mark.asyncio
async def test_verify_sends_signed_get_to_wallet_balances_and_reports_count_only():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["req"] = request
        return _ok(request)

    c = _client(handler)
    status = await c.verify_connection()
    req = seen["req"]
    assert req.method == "GET"
    assert req.url.host == "api.india.delta.exchange"
    assert req.url.path == "/v2/wallet/balances"
    assert req.headers["api-key"] == FAKE_KEY
    assert req.headers["signature"] == generate_signature(
        FAKE_SECRET, "GET", req.headers["timestamp"], "/v2/wallet/balances"
    )
    assert status.authenticated and status.status == "connected"
    assert status.wallet_asset_count == 2
    assert "USD" not in json.dumps(status.as_dict())
    await c.aclose()


def test_timestamp_refreshed_per_request():
    times = iter([100.2, 107.9])
    c = _client(_ok, time_fn=lambda: next(times))
    assert c.build_signed_request("GET", "/v2/x")[1]["timestamp"] == "100"
    assert c.build_signed_request("GET", "/v2/x")[1]["timestamp"] == "107"


def test_client_is_get_only():
    public = [n for n in dir(DeltaAuthClient) if not n.startswith("_")]
    for banned in ("order", "cancel", "position", "leverage", "withdraw", "transfer", "post", "put", "delete"):
        assert not any(banned in n.lower() for n in public), banned
    src = Path(delta_auth.__file__).read_text()
    assert "_client.post" not in src and "_client.put" not in src and "_client.delete" not in src


# ---------- missing credentials ----------
@pytest.mark.asyncio
@pytest.mark.parametrize("key,secret", [(None, None), (FAKE_KEY, None), (None, FAKE_SECRET), ("  ", "  ")])
async def test_missing_credentials_no_network(key, secret):
    def handler(request):  # pragma: no cover - must not be called
        raise AssertionError("no request expected")

    c = _client(handler, key=key, secret=secret)
    status = await c.verify_connection()
    assert status.status == "not_configured" and not status.authenticated
    with pytest.raises(DeltaCredentialsMissingError):
        c.build_signed_request("GET", "/v2/x")


# ---------- error handling ----------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status_code,body,code",
    [
        (401, {"success": False, "error": {"code": "invalid_api_key"}}, "invalid_api_key"),
        (401, {"success": False, "error": {"code": "Signature Mismatch"}}, "Signature Mismatch"),
        (401, {"error": "SignatureExpired", "message": "your signature has expired"}, "SignatureExpired"),
        (403, {"success": False, "error": {"code": "ip_not_whitelisted_for_api_key"}}, "ip_not_whitelisted_for_api_key"),
    ],
)
async def test_invalid_credentials_responses(status_code, body, code):
    c = _client(lambda r: httpx.Response(status_code, json=body))
    status = await c.verify_connection()
    assert status.status == "rejected" and not status.authenticated
    assert status.error_code == code and status.http_status == status_code
    assert FAKE_KEY not in status.detail and FAKE_SECRET not in status.detail


@pytest.mark.asyncio
async def test_success_false_with_200_is_rejected():
    c = _client(lambda r: httpx.Response(200, json={"success": False, "error": {"code": "invalid_api_key"}}))
    assert (await c.verify_connection()).status == "rejected"


@pytest.mark.asyncio
async def test_non_json_and_server_error():
    c = _client(lambda r: httpx.Response(502, text="<html>bad gateway</html>"))
    s = await c.verify_connection()
    assert s.status == "error" and s.http_status == 502 and "html" not in s.detail
    c2 = _client(lambda r: httpx.Response(200, text="not json"))
    assert (await c2.verify_connection()).status == "error"


@pytest.mark.asyncio
async def test_timeout_and_network_errors_are_sanitized():
    def boom_timeout(request):
        raise httpx.ReadTimeout(f"timeout {FAKE_SECRET}", request=request)

    def boom_net(request):
        raise httpx.ConnectError(f"conn {FAKE_KEY} {FAKE_SECRET}", request=request)

    s = await _client(boom_timeout).verify_connection()
    assert s.status == "timeout"
    s2 = await _client(boom_net).verify_connection()
    assert s2.status == "network_error"
    for st in (s, s2):
        assert FAKE_KEY not in st.detail and FAKE_SECRET not in st.detail

    with pytest.raises(DeltaAuthTimeoutError) as ei:
        await _client(boom_timeout)._get("/v2/x")
    assert FAKE_SECRET not in str(ei.value) and ei.value.__cause__ is None
    with pytest.raises(DeltaAuthTransportError) as ei2:
        await _client(boom_net)._get("/v2/x")
    assert FAKE_KEY not in str(ei2.value)
    with pytest.raises(DeltaAuthRejectedError):
        await _client(lambda r: httpx.Response(401, json={"error": {"code": "invalid_api_key"}}))._get("/v2/x")


def test_nonconforming_error_code_not_echoed():
    assert delta_auth._error_code({"error": {"code": f"leak {FAKE_SECRET}!!"}}) is None


# ---------- masking ----------
def test_secret_masking_in_repr_settings_and_logs(caplog):
    c = _client(_ok)
    assert FAKE_KEY not in repr(c) and FAKE_SECRET not in repr(c)
    s = Settings(delta_api_key=FAKE_KEY, delta_api_secret=FAKE_SECRET)
    assert FAKE_KEY not in repr(s) and FAKE_SECRET not in repr(s)
    assert FAKE_SECRET not in str(s.model_dump()) and FAKE_SECRET not in s.model_dump_json()
    assert s.delta_api_secret.get_secret_value() == FAKE_SECRET


@pytest.mark.asyncio
async def test_nothing_logged(caplog):
    caplog.set_level(logging.DEBUG)
    await _client(_ok).verify_connection()
    await _client(lambda r: httpx.Response(401, json={"error": {"code": "invalid_api_key"}})).verify_connection()
    text = caplog.text
    assert FAKE_KEY not in text and FAKE_SECRET not in text


# ---------- settings ----------
def test_settings_default_absent_and_blank_to_none(monkeypatch):
    assert Settings().delta_api_key is None and Settings().delta_api_secret is None
    monkeypatch.setenv("DELTA_API_KEY", "  ")
    monkeypatch.setenv("DELTA_API_SECRET", "")
    s = Settings()
    assert s.delta_api_key is None and s.delta_api_secret is None
    monkeypatch.setenv("DELTA_API_KEY", FAKE_KEY)
    monkeypatch.setenv("DELTA_API_SECRET", FAKE_SECRET)
    s = Settings()
    c = DeltaAuthClient.from_settings(s)
    assert c.credentials_configured and c.base_url == "https://api.india.delta.exchange"


# ---------- local credential script ----------
def _load_script():
    path = Path(__file__).resolve().parent.parent / "scripts" / "set_delta_credentials.py"
    spec = importlib.util.spec_from_file_location("set_delta_credentials", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_merge_env_preserves_other_entries():
    m = _load_script()
    existing = "A=1\n# DELTA_API_KEY=old\nDELTA_API_KEY=oldkey\nB=two words"
    out = m.merge_env(existing, {"DELTA_API_KEY": "nk", "DELTA_API_SECRET": "ns"})
    assert out == "A=1\n# DELTA_API_KEY=old\nDELTA_API_KEY=nk\nB=two words\nDELTA_API_SECRET=ns\n"


def test_write_env_atomic_permissions(tmp_path):
    m = _load_script()
    p = tmp_path / ".env"
    p.write_text("X=1\n")
    os.chmod(p, 0o644)
    m.write_env_atomic(p, "X=1\nDELTA_API_KEY=k\n")
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert p.read_text() == "X=1\nDELTA_API_KEY=k\n"
    assert [f.name for f in tmp_path.iterdir()] == [".env"]


def test_script_rejects_bad_values():
    m = _load_script()
    for bad in ("", "a b", "a'b", "a\nb"):
        with pytest.raises(ValueError):
            m._clean(bad)


# ---------- public client regression ----------
def test_public_client_unchanged_and_unauthenticated():
    from app.exchange.delta_rest import DeltaRestClient

    src = Path(__import__("app.exchange.delta_rest", fromlist=["x"]).__file__).read_text()
    assert "api-key" not in src and "signature" not in src.lower().replace("signature(", "")
    assert DeltaRestClient().base_url == "https://api.india.delta.exchange"


@pytest.mark.asyncio
async def test_default_client_forces_ipv4_and_can_be_disabled():
    c = DeltaAuthClient(SecretStr(FAKE_KEY), SecretStr(FAKE_SECRET))
    pool = c._client._transport._pool
    assert pool._local_address == "0.0.0.0"
    await c.aclose()
    c2 = DeltaAuthClient(SecretStr(FAKE_KEY), SecretStr(FAKE_SECRET), force_ipv4=False)
    assert c2._client._transport._pool._local_address is None
    await c2.aclose()
