"""Authenticated, READ-ONLY client for Delta Exchange India.

Signing follows the official spec (https://docs.delta.exchange/#authentication):

    signature = hex(HMAC_SHA256(secret, METHOD + timestamp + path + query_string + body))

where ``query_string`` includes the leading ``?`` (empty when there are no
parameters) and ``timestamp`` is Unix seconds, identical to the ``timestamp``
header. Signatures are valid for only ~5 seconds, so every request is signed
immediately before it is sent and never retried with an old signature.

SAFETY: this module deliberately exposes GET requests only. There is no code
path for placing, modifying or cancelling orders, changing leverage, or moving
funds. Credentials are held as ``SecretStr`` and never appear in ``repr``,
logs, or exception messages.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlencode

import httpx
from pydantic import SecretStr

DEFAULT_INDIA_BASE_URL = "https://api.india.delta.exchange"
USER_AGENT = "tradosphere-ai-engine/0.1.0"
# Only documented read-only endpoint used for verification. (/v2/profile is
# rejected for API keys by Delta since 2026-08-19, so it is not used.)
WALLET_BALANCES_PATH = "/v2/wallet/balances"

logger = logging.getLogger(__name__)


class DeltaAuthError(Exception):
    """Base error. Messages never contain credentials, signatures or bodies."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


class DeltaCredentialsMissingError(DeltaAuthError):
    """DELTA_API_KEY / DELTA_API_SECRET are not configured."""


class DeltaAuthRejectedError(DeltaAuthError):
    """Delta rejected the credentials, signature, permissions or source IP."""


class DeltaAuthTimeoutError(DeltaAuthError):
    """The request timed out."""


class DeltaAuthTransportError(DeltaAuthError):
    """A network-level failure occurred."""


class DeltaAuthResponseError(DeltaAuthError):
    """Unexpected HTTP status or malformed response."""


def build_query_string(params: dict[str, Any] | None) -> str:
    """Canonical query string, with leading ``?`` (or ``''`` when empty).

    The exact same string is signed and sent, so they can never diverge.
    Parameters keep insertion order; ``None`` values are dropped; booleans are
    lower-cased.
    """
    if not params:
        return ""
    items: list[tuple[str, str]] = []
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        items.append((str(key), str(value)))
    if not items:
        return ""
    return "?" + urlencode(items)


def serialize_body(body: Any) -> str:
    """Compact JSON for signing/sending; ``''`` when there is no body."""
    if body is None or body == "":
        return ""
    if isinstance(body, str):
        return body
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False)


def generate_signature(
    secret: str,
    method: str,
    timestamp: str,
    path: str,
    query_string: str = "",
    body: str = "",
) -> str:
    """HMAC-SHA256 hex digest of ``METHOD + timestamp + path + query + body``."""
    message = f"{method.upper()}{timestamp}{path}{query_string}{body}"
    return hmac.new(
        secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
    ).hexdigest()


@dataclass(frozen=True)
class ConnectionStatus:
    """Result of a read-only verification. Contains no balances or secrets."""

    credentials_configured: bool
    authenticated: bool
    status: str  # not_configured | connected | rejected | timeout | network_error | error
    http_status: int | None = None
    error_code: str | None = None
    wallet_asset_count: int | None = None
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "credentials_configured": self.credentials_configured,
            "authenticated": self.authenticated,
            "status": self.status,
            "http_status": self.http_status,
            "error_code": self.error_code,
            "wallet_asset_count": self.wallet_asset_count,
            "detail": self.detail,
        }


class DeltaAuthClient:
    """Signed read-only (GET) client. One request per call, no retries."""

    def __init__(
        self,
        api_key: SecretStr | None,
        api_secret: SecretStr | None,
        *,
        base_url: str = DEFAULT_INDIA_BASE_URL,
        timeout: float = 10.0,
        user_agent: str = USER_AGENT,
        client: httpx.AsyncClient | None = None,
        time_fn: Callable[[], float] = time.time,
        force_ipv4: bool = True,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self._key = api_key
        self._secret = api_secret
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.user_agent = user_agent
        self._time_fn = time_fn
        self._owns_client = client is None
        if client is None:
            # Delta key whitelists are per-IP; dual-stack hosts may otherwise connect
            # from an IPv6 address that is not whitelisted (and IPv6 privacy
            # addresses rotate). Binding to 0.0.0.0 forces IPv4.
            transport = (
                httpx.AsyncHTTPTransport(local_address="0.0.0.0") if force_ipv4 else None
            )
            client = httpx.AsyncClient(timeout=httpx.Timeout(timeout), transport=transport)
        self._client = client

    @classmethod
    def from_settings(cls, settings: Any, **kwargs: Any) -> DeltaAuthClient:
        return cls(
            settings.delta_api_key,
            settings.delta_api_secret,
            base_url=settings.delta_rest_base_url,
            timeout=settings.delta_rest_timeout_seconds,
            **kwargs,
        )

    def __repr__(self) -> str:
        return (
            f"DeltaAuthClient(base_url={self.base_url!r}, "
            f"credentials_configured={self.credentials_configured})"
        )

    @property
    def credentials_configured(self) -> bool:
        return bool(
            self._key
            and self._secret
            and self._key.get_secret_value().strip()
            and self._secret.get_secret_value().strip()
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> DeltaAuthClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def build_signed_request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: Any = None,
    ) -> tuple[str, dict[str, str], str]:
        """Return ``(url, headers, body_str)`` signed with a fresh timestamp."""
        if not self.credentials_configured:
            raise DeltaCredentialsMissingError(
                "Delta API credentials are not configured (DELTA_API_KEY / DELTA_API_SECRET)"
            )
        assert self._key is not None and self._secret is not None
        timestamp = str(int(self._time_fn()))
        query = build_query_string(params)
        body_str = serialize_body(body)
        signature = generate_signature(
            self._secret.get_secret_value().strip(),
            method,
            timestamp,
            path,
            query,
            body_str,
        )
        headers = {
            "api-key": self._key.get_secret_value().strip(),
            "timestamp": timestamp,
            "signature": signature,
            "User-Agent": self.user_agent,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        return f"{self.base_url}{path}{query}", headers, body_str

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        url, headers, _ = self.build_signed_request("GET", path, params)
        try:
            response = await self._client.get(url, headers=headers, timeout=self.timeout)
        except httpx.TimeoutException as exc:
            raise DeltaAuthTimeoutError(
                f"Request to {path} timed out ({type(exc).__name__})"
            ) from None
        except httpx.HTTPError as exc:
            raise DeltaAuthTransportError(
                f"Network error calling {path} ({type(exc).__name__})"
            ) from None

        payload: Any = None
        try:
            payload = response.json()
        except ValueError:
            pass

        if response.status_code >= 400:
            code = _error_code(payload)
            if response.status_code in (401, 403):
                raise DeltaAuthRejectedError(
                    f"Delta rejected the authenticated request (HTTP {response.status_code}, "
                    f"{code or 'no error code'})",
                    status_code=response.status_code,
                    error_code=code,
                )
            raise DeltaAuthResponseError(
                f"HTTP {response.status_code} from {path} ({code or 'no error code'})",
                status_code=response.status_code,
                error_code=code,
            )
        if not isinstance(payload, dict):
            raise DeltaAuthResponseError(
                f"Malformed response from {path}", status_code=response.status_code
            )
        if payload.get("success") is False:
            code = _error_code(payload)
            raise DeltaAuthRejectedError(
                f"Delta returned success=false ({code or 'no error code'})",
                status_code=response.status_code,
                error_code=code,
            )
        return payload

    async def verify_connection(self) -> ConnectionStatus:
        """Read-only check via ``GET /v2/wallet/balances``.

        Only the number of wallet rows is reported; balances are neither
        returned, logged nor stored.
        """
        if not self.credentials_configured:
            return ConnectionStatus(False, False, "not_configured",
                                    detail="DELTA_API_KEY / DELTA_API_SECRET not set")
        try:
            payload = await self._get(WALLET_BALANCES_PATH)
        except DeltaAuthRejectedError as exc:
            return ConnectionStatus(True, False, "rejected", exc.status_code,
                                    exc.error_code, detail=str(exc))
        except DeltaAuthTimeoutError as exc:
            return ConnectionStatus(True, False, "timeout", detail=str(exc))
        except DeltaAuthTransportError as exc:
            return ConnectionStatus(True, False, "network_error", detail=str(exc))
        except DeltaAuthError as exc:
            return ConnectionStatus(True, False, "error", exc.status_code,
                                    exc.error_code, detail=str(exc))
        result = payload.get("result")
        count = len(result) if isinstance(result, list) else None
        return ConnectionStatus(True, True, "connected", 200, None, count,
                                "Authenticated read-only request accepted")


def _error_code(payload: Any) -> str | None:
    """Extract a short error code only (never the raw body)."""
    if not isinstance(payload, dict):
        return None
    err = payload.get("error")
    code: Any = None
    if isinstance(err, dict):
        code = err.get("code")
    elif isinstance(err, str):
        code = err
    if code is None:
        return None
    text = str(code)
    return text[:64] if text.replace("_", "").replace(" ", "").isalnum() else None
