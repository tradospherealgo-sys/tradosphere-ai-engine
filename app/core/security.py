"""Local workstation API security boundary: Host/Origin validation, token auth, and bounded rate limiting.

Threat Model (Single-User Localhost Workstation):
- Backend binds to loopback (`127.0.0.1`) by default and refuses non-loopback binding unless
  `allow_non_loopback_bind=True` AND a non-empty `local_api_token` is configured.
- Host-header validation blocks DNS-rebinding attacks from external hostnames.
- Origin and `Sec-Fetch-Site` validation on mutating requests blocks cross-site CSRF from
  arbitrary browser tabs while allowing the configured local frontend origins (`5173`, `4173`).
- Bounded in-memory sliding-window rate limiting caps burst abuse on expensive/mutating routes
  (AI inference, backtests, options analytics, paper/risk mutations) with O(1) bounded memory.
- Optional `LOCAL_API_TOKEN` enforces constant-time bearer/header authentication on mutations
  (and all non-health routes when non-loopback binding is enabled).
- Remaining Local-Process Risk: Loopback binding alone does NOT isolate against other processes
  running under the same local OS user account unless `LOCAL_API_TOKEN` is configured.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
import hmac
import threading
import time
from urllib.parse import urlparse

from fastapi import Request

LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_TEST_HOSTS: frozenset[str] = frozenset({"testserver", "test"})
_MUTATING_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def is_loopback_host(host: str) -> bool:
    """Return True if host string identifies a local loopback address."""
    cleaned = host.strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    return cleaned in LOOPBACK_HOSTS


def extract_hostname_from_host_header(raw_host: str | None) -> str | None:
    """Parse hostname (without port) from an HTTP Host header safely."""
    if not raw_host:
        return None
    cleaned = raw_host.strip().lower()
    if not cleaned:
        return None
    if cleaned.startswith("["):
        end_bracket = cleaned.find("]")
        if end_bracket == -1:
            return None
        return cleaned[1:end_bracket]
    if ":" in cleaned:
        host_part, _, port_part = cleaned.rpartition(":")
        if port_part.isdigit():
            return host_part
    return cleaned


def normalize_origin(raw_origin: str | None) -> str | None:
    """Normalize `scheme://host[:port]` origin string; return None if invalid."""
    if not raw_origin:
        return None
    cleaned = raw_origin.strip()
    if not cleaned or cleaned.lower() == "null":
        return "__null__"
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return "__invalid__"
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def is_allowed_host_header(request: Request) -> bool:
    """Validate HTTP Host header against loopback names (plus ASGI test hosts in test transport)."""
    raw_host = request.headers.get("host")
    if raw_host is None:
        return True
    hostname = extract_hostname_from_host_header(raw_host)
    if hostname is None:
        return False
    if hostname in LOOPBACK_HOSTS:
        return True
    client_host = request.client.host if request.client is not None else None
    if hostname in _TEST_HOSTS and (request.client is None or client_host == "testclient"):
        return True
    return False


def build_allowed_origins(cors_allowed_origins: list[str], port: int) -> frozenset[str]:
    """Combine configured frontend origins with backend loopback origins."""
    allowed: set[str] = set()
    for origin in cors_allowed_origins:
        norm = normalize_origin(origin)
        if norm and not norm.startswith("__"):
            allowed.add(norm)
    for host in ("127.0.0.1", "localhost"):
        allowed.add(f"http://{host}:{port}")
        allowed.add(f"http://{host}")
    allowed.add(f"http://[::1]:{port}")
    return frozenset(allowed)


def is_allowed_request_origin(request: Request, allowed_origins: frozenset[str]) -> bool:
    """Validate Origin and Sec-Fetch-Site headers on mutating requests."""
    if request.method.upper() not in _MUTATING_METHODS:
        return True

    raw_origin = request.headers.get("origin")
    if raw_origin is not None:
        norm_origin = normalize_origin(raw_origin)
        if norm_origin not in allowed_origins:
            return False

    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site == "cross-site":
        if raw_origin is None or normalize_origin(raw_origin) not in allowed_origins:
            return False

    return True


def verify_local_api_token(request: Request, expected_token: str | None, *, require_on_reads: bool = False) -> bool:
    """Check X-Tradosphere-Token or Bearer token when local_api_token is configured."""
    if not expected_token:
        return True
    method = request.method.upper()
    if method == "OPTIONS":
        return True
    if not require_on_reads and method not in _MUTATING_METHODS:
        return True
    if request.url.path == "/health":
        return True

    provided = request.headers.get("x-tradosphere-token")
    if not provided:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
    if not provided:
        return False
    return hmac.compare_digest(provided.strip(), expected_token)


@dataclass(frozen=True, slots=True)
class RateLimitRule:
    bucket_name: str
    limit: int
    window_seconds: float


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    allowed: bool
    retry_after_seconds: int = 0
    bucket_name: str = ""
    limit: int = 0


class BoundedRateLimiter:
    """Thread-safe, bounded-memory sliding-window rate limiter for local API protection."""

    def __init__(
        self,
        *,
        max_buckets: int = 1024,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        if max_buckets <= 0:
            raise ValueError("max_buckets must be positive")
        self._max_buckets = max_buckets
        self._clock = clock_fn or time.monotonic
        self._lock = threading.Lock()
        self._buckets: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()

    @property
    def bucket_count(self) -> int:
        with self._lock:
            return len(self._buckets)

    def check(self, *, client_key: str, rule: RateLimitRule) -> RateLimitDecision:
        if rule.limit <= 0 or rule.window_seconds <= 0:
            return RateLimitDecision(allowed=True, bucket_name=rule.bucket_name, limit=rule.limit)

        now = self._clock()
        cutoff = now - rule.window_seconds
        key = (rule.bucket_name, client_key)

        with self._lock:
            q = self._buckets.get(key)
            if q is None:
                if len(self._buckets) >= self._max_buckets:
                    self._buckets.popitem(last=False)
                q = deque()
                self._buckets[key] = q
            else:
                self._buckets.move_to_end(key)

            while q and q[0] <= cutoff:
                q.popleft()

            if len(q) >= rule.limit:
                oldest = q[0]
                retry_after = max(1, int((oldest + rule.window_seconds) - now) + 1)
                return RateLimitDecision(
                    allowed=False,
                    retry_after_seconds=retry_after,
                    bucket_name=rule.bucket_name,
                    limit=rule.limit,
                )

            q.append(now)
            return RateLimitDecision(
                allowed=True,
                bucket_name=rule.bucket_name,
                limit=rule.limit,
            )


def classify_rate_limit_rule(
    *,
    method: str,
    path: str,
    ai_limit: int,
    backtest_limit: int,
    options_limit: int,
    mutations_limit: int,
) -> RateLimitRule | None:
    """Return applicable rate-limit rule for expensive or mutating endpoints."""
    upper_method = method.upper()
    if upper_method == "OPTIONS":
        return None

    if upper_method == "POST" and (
        path == "/ai/analyze" or (path.startswith("/ai/providers/") and path.endswith("/health"))
    ):
        return RateLimitRule(bucket_name="ai_inference", limit=ai_limit, window_seconds=60.0)

    if upper_method == "POST" and path == "/backtests/run":
        return RateLimitRule(bucket_name="backtests", limit=backtest_limit, window_seconds=60.0)

    if path.startswith("/options/"):
        return RateLimitRule(bucket_name="options_analytics", limit=options_limit, window_seconds=60.0)

    if upper_method in _MUTATING_METHODS:
        return RateLimitRule(bucket_name="mutations", limit=mutations_limit, window_seconds=60.0)

    return None
