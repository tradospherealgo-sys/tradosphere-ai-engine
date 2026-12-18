"""SSRF, DNS-rebinding, and redirect-safe URL validation for AI providers."""

from __future__ import annotations

from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
import socket
from urllib.parse import urlsplit

import httpcore
import httpx

_CGNAT_V4 = ip_network("100.64.0.0/10")
_METADATA_HOSTNAMES = frozenset(
    {
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "169.254.169.254",
    }
)
STANDARD_CLOUD_PROVIDERS = frozenset(
    {"openai", "gemini", "anthropic", "groq", "openrouter", "openai_compatible"}
)


class AiProviderUrlError(ValueError):
    """Sanitized URL policy violation for AI provider endpoints."""


def _unwrap_ip(raw_ip: IPv4Address | IPv6Address) -> IPv4Address | IPv6Address:
    if isinstance(raw_ip, IPv6Address) and raw_ip.ipv4_mapped is not None:
        return raw_ip.ipv4_mapped
    return raw_ip


def _is_blocked_common_ip(addr: IPv4Address | IPv6Address) -> bool:
    ip = _unwrap_ip(addr)
    if (
        ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
    ):
        return True
    if isinstance(ip, IPv4Address) and ip in _CGNAT_V4:
        return True
    return False


def _validate_resolved_ip(
    raw_ip: str,
    *,
    provider_id: str,
    allow_non_loopback: bool,
) -> str:
    try:
        parsed_ip = _unwrap_ip(ip_address(raw_ip.split("%", 1)[0]))
    except ValueError as exc:
        raise AiProviderUrlError("Invalid resolved IP address for AI provider") from exc

    if _is_blocked_common_ip(parsed_ip):
        raise AiProviderUrlError(
            "AI provider destination resolves to a blocked link-local or reserved address"
        )

    if provider_id == "local_openai":
        if not allow_non_loopback and not parsed_ip.is_loopback:
            raise AiProviderUrlError(
                "local_openai endpoint must resolve strictly to a loopback address"
            )
        return str(parsed_ip)

    if parsed_ip.is_loopback or parsed_ip.is_private:
        raise AiProviderUrlError(
            "Cloud AI provider URL cannot target private or loopback networks"
        )
    return str(parsed_ip)


def validate_provider_base_url(
    raw_url: str,
    *,
    provider_id: str,
    allow_non_loopback: bool = False,
    resolve_dns: bool = False,
) -> str:
    """Validate AI provider base URL scheme, authority, port, and destination IPs."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise AiProviderUrlError("AI provider base_url must be non-empty")
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise AiProviderUrlError("AI provider base_url contains invalid whitespace or control characters")

    try:
        hx_url = httpx.URL(cleaned)
    except httpx.InvalidURL as exc:
        raise AiProviderUrlError("Malformed AI provider base_url") from exc

    split = urlsplit(cleaned)
    scheme = (split.scheme or "").lower()
    allowed_schemes = ("http", "https") if provider_id == "local_openai" else ("https",)
    if scheme not in allowed_schemes:
        raise AiProviderUrlError(
            f"Unsupported URL scheme '{scheme}' for provider '{provider_id}'"
        )

    if split.username is not None or split.password is not None:
        raise AiProviderUrlError("Embedded URL credentials are not allowed in AI provider base_url")
    if split.query or split.fragment:
        raise AiProviderUrlError("Query strings and fragments are not allowed in AI provider base_url")

    hostname = (split.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise AiProviderUrlError("AI provider base_url must include a valid hostname")
    if hostname in _METADATA_HOSTNAMES:
        raise AiProviderUrlError("AI provider destination hostname is blocked")

    try:
        port = split.port
    except ValueError as exc:
        raise AiProviderUrlError("Invalid TCP port in AI provider base_url") from exc
    if port is not None and not (1 <= port <= 65535):
        raise AiProviderUrlError("TCP port in AI provider base_url must be between 1 and 65535")

    effective_port = port or (443 if scheme == "https" else 80)

    # Reject unsafe literal IPs even before DNS resolution
    literal_ip: IPv4Address | IPv6Address | None = None
    try:
        literal_ip = ip_address(hostname.split("%", 1)[0])
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        _validate_resolved_ip(
            str(literal_ip),
            provider_id=provider_id,
            allow_non_loopback=allow_non_loopback,
        )
    elif resolve_dns:
        resolve_host_and_validate_ips(
            hostname,
            effective_port,
            provider_id=provider_id,
            allow_non_loopback=allow_non_loopback,
        )

    normalized = str(hx_url).rstrip("/")
    return normalized


def resolve_host_and_validate_ips(
    hostname: str,
    port: int,
    *,
    provider_id: str,
    allow_non_loopback: bool = False,
) -> list[str]:
    """Resolve hostname via OS DNS and ensure every address passes destination checks."""
    clean_host = hostname.strip().lower().rstrip(".")
    if clean_host in _METADATA_HOSTNAMES:
        raise AiProviderUrlError("AI provider destination hostname is blocked")

    try:
        literal = ip_address(clean_host.split("%", 1)[0])
        return [
            _validate_resolved_ip(
                str(literal),
                provider_id=provider_id,
                allow_non_loopback=allow_non_loopback,
            )
        ]
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise AiProviderUrlError("Unable to resolve AI provider hostname") from exc

    validated_ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0])
        checked = _validate_resolved_ip(
            raw_ip,
            provider_id=provider_id,
            allow_non_loopback=allow_non_loopback,
        )
        if checked not in validated_ips:
            validated_ips.append(checked)

    if not validated_ips:
        raise AiProviderUrlError("AI provider hostname resolved to zero usable addresses")
    return validated_ips


class ValidatedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Pin TCP connections to freshly validated IPs to defeat DNS rebinding."""

    def __init__(
        self,
        *,
        provider_id: str,
        allow_non_loopback: bool = False,
        inner: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._provider_id = provider_id
        self._allow_non_loopback = allow_non_loopback
        self._inner = inner or httpcore.AsyncNetworkBackend()
        if type(self._inner) is httpcore.AsyncNetworkBackend:
            from httpcore._backends.auto import AutoBackend

            self._inner = AutoBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> httpcore.AsyncNetworkStream:
        validated_ips = resolve_host_and_validate_ips(
            host,
            port,
            provider_id=self._provider_id,
            allow_non_loopback=self._allow_non_loopback,
        )
        last_exc: Exception | None = None
        for ip_str in validated_ips:
            try:
                return await self._inner.connect_tcp(
                    ip_str,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,  # type: ignore[arg-type]
                )
            except Exception as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc
        raise AiProviderUrlError("Failed establishing validated connection to AI provider")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: object = None,
    ) -> httpcore.AsyncNetworkStream:
        raise AiProviderUrlError("Unix domain sockets are not permitted for AI providers")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _PinnedTransport(httpx.AsyncHTTPTransport):
    """AsyncHTTPTransport using DNS-pinned ValidatedNetworkBackend."""

    def __init__(
        self,
        *,
        provider_id: str,
        allow_non_loopback: bool = False,
    ) -> None:
        super().__init__()
        self._pool._network_backend = ValidatedNetworkBackend(
            provider_id=provider_id,
            allow_non_loopback=allow_non_loopback,
        )


def build_secure_provider_http_client(
    *,
    timeout: float,
    provider_id: str,
    allow_non_loopback: bool = False,
) -> httpx.AsyncClient:
    """Create a redirect-disabled, DNS-pinned AsyncClient for AI requests."""
    transport = _PinnedTransport(
        provider_id=provider_id,
        allow_non_loopback=allow_non_loopback,
    )
    return httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
        transport=transport,
    )
