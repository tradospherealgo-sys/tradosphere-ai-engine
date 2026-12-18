"""Async REST market-data client for Delta Exchange India public endpoints."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
import random
import time
from typing import Any

import httpx
from pydantic import ValidationError

from app.exchange.schemas import (
    DeltaProduct,
    DeltaTicker,
    ProductsPage,
    RateLimitQuota,
    RawCandle,
    RawFundingCandle,
)

DEFAULT_INDIA_REST_BASE_URL = "https://api.india.delta.exchange"
_TRANSIENT_STATUS_CODES = frozenset({500, 502, 503, 504})
_SUPPORTED_REST_RESOLUTIONS = frozenset(
    {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "1d", "1w"}
)


logger = logging.getLogger(__name__)

class DeltaRestError(Exception):
    """Base exception for Delta Exchange REST client failures."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code


class DeltaClientClosedError(DeltaRestError):
    """Raised when a request is attempted after the client has been closed."""


class DeltaTimeoutError(DeltaRestError):
    """Raised when an HTTP request times out after bounded retries."""


class DeltaTransportError(DeltaRestError):
    """Raised when a network/transport error occurs after bounded retries."""


class DeltaHttpError(DeltaRestError):
    """Raised for non-2xx HTTP responses or malformed payloads."""


class DeltaExchangeError(DeltaRestError):
    """Raised when Delta returns an API error payload (e.g. success=false)."""


class DeltaRateLimitError(DeltaHttpError):
    """Raised on HTTP 429 without aggressive retrying."""

    def __init__(
        self,
        message: str,
        *,
        retry_after_ms: int | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message, status_code=429, error_code=error_code)
        self.retry_after_ms = retry_after_ms


class DeltaPaginationError(DeltaRestError):
    """Raised when cursor pagination repeats a cursor or exceeds max_pages."""


def _parse_retry_after_ms(headers: httpx.Headers) -> int | None:
    raw = headers.get("x-rate-limit-reset")
    if raw is not None:
        try:
            return max(0, int(raw.strip()))
        except ValueError:
            pass
    retry_after = headers.get("retry-after")
    if retry_after is not None:
        try:
            return max(0, int(float(retry_after.strip()) * 1000))
        except ValueError:
            pass
    return None


def _extract_exchange_error(payload: Any) -> tuple[str | None, str]:
    if not isinstance(payload, dict):
        return None, "Unexpected non-object error response"
    err = payload.get("error")
    if isinstance(err, dict):
        code = err.get("code")
        code_str = str(code) if code is not None else None
        return code_str, f"Delta API error ({code_str or 'unknown'})"
    if isinstance(err, str):
        msg = payload.get("message")
        detail = f"{err}: {msg}" if msg else err
        return err, f"Delta API error ({detail})"
    return None, "Delta API returned success=false"


def _to_epoch_seconds(value: int | datetime) -> int:
    if isinstance(value, bool):
        raise ValueError("Timestamp cannot be a boolean")
    if isinstance(value, float):
        raise ValueError(
            "Timestamp must be an integer Unix epoch (seconds) or datetime, not float"
        )
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return int(dt.astimezone(timezone.utc).timestamp())
    if not isinstance(value, int):
        raise ValueError("Timestamp must be an integer Unix epoch (seconds) or datetime")
    return value


class DeltaRestClient:
    """Async public market-data client for Delta Exchange India."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        timeout: float = 10.0,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.25,
        jitter_factor: float = 0.25,
        jitter_fn: Callable[[float], float] | None = None,
        user_agent: str = "tradosphere-ai-engine/0.1.0",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        if retry_backoff_seconds < 0:
            raise ValueError("retry_backoff_seconds cannot be negative")
        if not 0.0 <= jitter_factor <= 1.0:
            raise ValueError("jitter_factor must be between 0.0 and 1.0")

        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self.jitter_factor = jitter_factor
        self._jitter_fn = jitter_fn or (lambda max_jitter: random.uniform(0.0, max_jitter))
        self._owns_client = client is None
        self._closed = False
        # (contract_types, states) -> (monotonic fetched_at, products); see get_products_cached
        self._products_cache: dict[tuple[tuple[str, ...], tuple[str, ...]], tuple[float, list[DeltaProduct]]] = {}
        self._products_locks: dict[tuple[tuple[str, ...], tuple[str, ...]], asyncio.Lock] = {}

        if client is None:
            resolved_base = (base_url or DEFAULT_INDIA_REST_BASE_URL).rstrip("/")
            self.base_url = resolved_base
            self._use_relative_url = True
            self._client = httpx.AsyncClient(
                base_url=resolved_base,
                timeout=httpx.Timeout(timeout),
                headers={
                    "Accept": "application/json",
                    "User-Agent": user_agent,
                },
            )
        else:
            self._client = client
            client_base = str(client.base_url).rstrip("/") if client.base_url else ""
            if base_url is not None:
                self.base_url = base_url.rstrip("/")
                self._use_relative_url = False
            elif client_base:
                self.base_url = client_base
                self._use_relative_url = True
            else:
                self.base_url = DEFAULT_INDIA_REST_BASE_URL
                self._use_relative_url = False

    async def __aenter__(self) -> DeltaRestClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Mark client closed and close owned HTTPX client resources."""
        self._closed = True
        if self._owns_client:
            await self._client.aclose()

    def _ensure_open(self) -> None:
        if self._closed or self._client.is_closed:
            raise DeltaClientClosedError(
                "DeltaRestClient is closed and cannot send requests"
            )

    def _compute_backoff_delay(self, attempt: int) -> float:
        base_delay = self.retry_backoff_seconds * (2**attempt)
        if base_delay <= 0:
            return 0.0
        max_jitter = base_delay * self.jitter_factor
        jitter = max(0.0, self._jitter_fn(max_jitter)) if max_jitter > 0 else 0.0
        return base_delay + jitter

    async def _sleep_backoff(self, attempt: int) -> None:
        delay = self._compute_backoff_delay(attempt)
        if delay > 0:
            await asyncio.sleep(delay)

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> Any:
        self._ensure_open()
        url = path if self._use_relative_url else f"{self.base_url}{path}"
        last_exc: DeltaRestError | None = None

        for attempt in range(self.max_retries + 1):
            try:
                response = await self._client.request(
                    method,
                    url,
                    params=params,
                    timeout=self.timeout,
                )
            except httpx.TimeoutException as exc:
                last_exc = DeltaTimeoutError(
                    f"Request timed out calling {path}: {type(exc).__name__}"
                )
                if attempt < self.max_retries:
                    await self._sleep_backoff(attempt)
                    continue
                raise last_exc from exc
            except httpx.TransportError as exc:
                last_exc = DeltaTransportError(
                    f"Transport error calling {path}: {type(exc).__name__}"
                )
                if attempt < self.max_retries:
                    await self._sleep_backoff(attempt)
                    continue
                raise last_exc from exc

            if response.status_code == 429:
                retry_after_ms = _parse_retry_after_ms(response.headers)
                error_code = self._try_extract_error_code(response)
                raise DeltaRateLimitError(
                    f"Rate limited (HTTP 429) on {path}",
                    retry_after_ms=retry_after_ms,
                    error_code=error_code,
                )

            if response.status_code in _TRANSIENT_STATUS_CODES:
                last_exc = DeltaHttpError(
                    f"Transient HTTP {response.status_code} on {path}",
                    status_code=response.status_code,
                )
                if attempt < self.max_retries:
                    await self._sleep_backoff(attempt)
                    continue
                raise last_exc

            payload = self._decode_json_body(response, path)

            if response.status_code >= 400:
                if isinstance(payload, dict) and (
                    payload.get("success") is False or "error" in payload
                ):
                    code, msg = _extract_exchange_error(payload)
                    raise DeltaExchangeError(
                        msg, status_code=response.status_code, error_code=code
                    )
                raise DeltaHttpError(
                    f"HTTP {response.status_code} on {path}",
                    status_code=response.status_code,
                )

            if isinstance(payload, dict) and payload.get("success") is False:
                code, msg = _extract_exchange_error(payload)
                raise DeltaExchangeError(
                    msg, status_code=response.status_code, error_code=code
                )

            return payload

        if last_exc is not None:  # pragma: no cover - defensive fallback
            raise last_exc
        raise DeltaHttpError(f"Request failed unexpectedly on {path}")  # pragma: no cover

    @staticmethod
    def _try_extract_error_code(response: httpx.Response) -> str | None:
        try:
            payload = response.json()
        except ValueError:
            return None
        code, _ = _extract_exchange_error(payload)
        return code

    @staticmethod
    def _decode_json_body(response: httpx.Response, path: str) -> Any:
        try:
            return response.json()
        except ValueError as exc:
            if response.status_code >= 400:
                raise DeltaHttpError(
                    f"HTTP {response.status_code} with non-JSON body on {path}",
                    status_code=response.status_code,
                ) from exc
            raise DeltaHttpError(
                f"Malformed JSON response on {path}",
                status_code=response.status_code,
            ) from exc

    async def get_products_page(
        self,
        *,
        page_size: int | None = None,
        after: str | None = None,
        before: str | None = None,
        contract_types: Sequence[str] | None = None,
        states: Sequence[str] | None = None,
    ) -> ProductsPage:
        """Fetch a single cursor page from GET /v2/products."""
        params: dict[str, Any] = {}
        if page_size is not None:
            if page_size <= 0:
                raise ValueError("page_size must be positive")
            params["page_size"] = page_size
        if after is not None:
            params["after"] = after
        if before is not None:
            params["before"] = before
        if contract_types:
            params["contract_types"] = ",".join(contract_types)
        if states:
            params["states"] = ",".join(states)

        payload = await self._request_json("GET", "/v2/products", params=params or None)
        try:
            page = ProductsPage.model_validate(payload)
        except ValidationError as exc:
            raise DeltaHttpError(
                "Malformed /v2/products response schema", status_code=200
            ) from exc
        if not page.success:
            raise DeltaExchangeError(
                "Delta /v2/products returned success=false", status_code=200
            )
        return page

    async def get_products_cached(
        self,
        *,
        contract_types: Sequence[str] | None = None,
        states: Sequence[str] | None = None,
        ttl_seconds: float = 300.0,
        max_stale_seconds: float = 1800.0,
        force_refresh: bool = False,
    ) -> list[DeltaProduct]:
        """Product catalogue with a per-filter TTL cache and single-flight refresh.

        The unfiltered catalogue is ~15 pages (1,400+ products). Discovery, option
        analytics and manual-order enrichment used to download it independently; they
        now share one cached copy per filter. If a refresh fails, a copy up to
        ``max_stale_seconds`` old is served instead of failing the caller.
        """
        key = (tuple(sorted(contract_types or ())), tuple(sorted(states or ())))
        now = time.monotonic()
        cached = self._products_cache.get(key)
        if not force_refresh and cached is not None and now - cached[0] < ttl_seconds:
            return list(cached[1])
        lock = self._products_locks.setdefault(key, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            cached = self._products_cache.get(key)
            if not force_refresh and cached is not None and now - cached[0] < ttl_seconds:
                return list(cached[1])
            try:
                products = await self.get_all_products(
                    contract_types=list(key[0]) or None, states=list(key[1]) or None
                )
            except DeltaRestError:
                if cached is not None and now - cached[0] < max_stale_seconds:
                    logger.warning("Product catalogue refresh failed; serving cached copy")
                    return list(cached[1])
                raise
            if products:  # never pin an empty (likely transient) catalogue
                self._products_cache[key] = (time.monotonic(), products)
            return list(products)

    async def get_all_products(
        self,
        *,
        page_size: int = 100,
        contract_types: Sequence[str] | None = None,
        states: Sequence[str] | None = None,
        max_pages: int = 500,
    ) -> list[DeltaProduct]:
        """Iterate cursor pages from /v2/products with deduplication and loop guards."""
        if max_pages <= 0:
            raise ValueError("max_pages must be positive")

        products: list[DeltaProduct] = []
        seen_ids: set[int] = set()
        seen_cursors: set[str] = set()
        after: str | None = None

        for _ in range(max_pages):
            page = await self.get_products_page(
                page_size=page_size,
                after=after,
                contract_types=contract_types,
                states=states,
            )
            if not page.result:
                return products

            for product in page.result:
                if product.id not in seen_ids:
                    seen_ids.add(product.id)
                    products.append(product)

            next_cursor = page.meta.after if page.meta is not None else None
            if not next_cursor:
                return products
            if next_cursor == after or next_cursor in seen_cursors:
                raise DeltaPaginationError(
                    "Repeated pagination cursor detected on /v2/products"
                )
            seen_cursors.add(next_cursor)
            after = next_cursor

        raise DeltaPaginationError(
            f"Exceeded max_pages ({max_pages}) while paginating /v2/products"
        )

    async def get_historical_candles(
        self,
        *,
        symbol: str,
        resolution: str,
        start: int | datetime,
        end: int | datetime,
    ) -> list[RawCandle]:
        """Fetch raw historical OHLCV candles from GET /v2/history/candles."""
        clean_symbol = symbol.strip()
        if not clean_symbol:
            raise ValueError("symbol must be non-empty")
        if resolution not in _SUPPORTED_REST_RESOLUTIONS:
            raise ValueError(f"Unsupported resolution: {resolution!r}")

        start_ts = _to_epoch_seconds(start)
        end_ts = _to_epoch_seconds(end)
        if start_ts > end_ts:
            raise ValueError("start must be <= end")

        payload = await self._request_json(
            "GET",
            "/v2/history/candles",
            params={
                "symbol": clean_symbol,
                "resolution": resolution,
                "start": start_ts,
                "end": end_ts,
            },
        )
        if not isinstance(payload, dict) or payload.get("success") is not True:
            raise DeltaHttpError(
                "Malformed /v2/history/candles response envelope", status_code=200
            )
        raw_result = payload.get("result")
        if not isinstance(raw_result, list):
            raise DeltaHttpError(
                "Malformed /v2/history/candles result list", status_code=200
            )

        candles: list[RawCandle] = []
        for idx, item in enumerate(raw_result):
            if not isinstance(item, dict):
                raise DeltaHttpError(
                    f"Malformed candle entry at index {idx}", status_code=200
                )
            try:
                candles.append(RawCandle.model_validate(item))
            except ValidationError as exc:
                raise DeltaHttpError(
                    f"Malformed candle fields at index {idx}", status_code=200
                ) from exc
        return candles

    async def get_funding_history(
        self,
        *,
        symbol: str,
        resolution: str = "1h",
        start: int | datetime,
        end: int | datetime,
    ) -> list[RawFundingCandle]:
        """Fetch historical perpetual funding-rate candles from GET /v2/history/candles (FUNDING:{symbol})."""
        clean_symbol = symbol.strip()
        if not clean_symbol:
            raise ValueError("symbol must be non-empty")
        if resolution not in _SUPPORTED_REST_RESOLUTIONS:
            raise ValueError(f"Unsupported resolution: {resolution!r}")

        start_ts = _to_epoch_seconds(start)
        end_ts = _to_epoch_seconds(end)
        if start_ts > end_ts:
            raise ValueError("start must be <= end")

        query_symbol = (
            clean_symbol if clean_symbol.startswith("FUNDING:") else f"FUNDING:{clean_symbol}"
        )
        payload = await self._request_json(
            "GET",
            "/v2/history/candles",
            params={
                "symbol": query_symbol,
                "resolution": resolution,
                "start": start_ts,
                "end": end_ts,
            },
        )
        if not isinstance(payload, dict) or payload.get("success") is not True:
            raise DeltaHttpError(
                "Malformed /v2/history/candles funding response envelope", status_code=200
            )
        raw_result = payload.get("result")
        if not isinstance(raw_result, list):
            raise DeltaHttpError(
                "Malformed /v2/history/candles funding result list", status_code=200
            )

        candles: list[RawFundingCandle] = []
        for idx, item in enumerate(raw_result):
            if not isinstance(item, dict):
                raise DeltaHttpError(
                    f"Malformed funding candle entry at index {idx}", status_code=200
                )
            try:
                candles.append(RawFundingCandle.model_validate(item))
            except ValidationError as exc:
                raise DeltaHttpError(
                    f"Malformed funding candle fields at index {idx}", status_code=200
                ) from exc
        return candles

    async def get_rate_limit_quota(self) -> RateLimitQuota:
        """Fetch public IP/user rate-limit quota from GET /v2/rate_limits/quota."""
        payload = await self._request_json("GET", "/v2/rate_limits/quota")
        try:
            return RateLimitQuota.model_validate(payload)
        except ValidationError as exc:
            raise DeltaHttpError(
                "Malformed /v2/rate_limits/quota response schema", status_code=200
            ) from exc

    async def get_tickers(
        self,
        *,
        contract_types: Sequence[str] | None = None,
        underlying_asset_symbols: Sequence[str] | None = None,
        expiry_date: str | None = None,
    ) -> list[DeltaTicker]:
        """Fetch live public ticker snapshots from GET /v2/tickers."""
        params: dict[str, Any] = {}
        if contract_types:
            ct_items = (
                [c.strip() for c in contract_types.split(",") if c.strip()]
                if isinstance(contract_types, str)
                else [c.strip() for c in contract_types if c.strip()]
            )
            if ct_items:
                params["contract_types"] = ",".join(ct_items)
        if underlying_asset_symbols:
            sym_items = (
                [s.strip() for s in underlying_asset_symbols.split(",") if s.strip()]
                if isinstance(underlying_asset_symbols, str)
                else [s.strip() for s in underlying_asset_symbols if s.strip()]
            )
            if sym_items:
                params["underlying_asset_symbols"] = ",".join(sym_items)
        if expiry_date is not None and expiry_date.strip():
            params["expiry_date"] = expiry_date.strip()

        payload = await self._request_json("GET", "/v2/tickers", params=params or None)
        if not isinstance(payload, dict) or payload.get("success") is not True:
            raise DeltaHttpError("Malformed /v2/tickers response envelope", status_code=200)
        raw_result = payload.get("result")
        if not isinstance(raw_result, list):
            raise DeltaHttpError("Malformed /v2/tickers result list", status_code=200)

        tickers: list[DeltaTicker] = []
        for idx, item in enumerate(raw_result):
            if not isinstance(item, dict):
                raise DeltaHttpError(f"Malformed ticker entry at index {idx}", status_code=200)
            try:
                tickers.append(DeltaTicker.model_validate(item))
            except ValidationError as exc:
                raise DeltaHttpError(
                    f"Malformed ticker fields at index {idx}", status_code=200
                ) from exc
        return tickers

    async def get_ticker(self, symbol: str) -> DeltaTicker:
        """Fetch a single instrument ticker snapshot from GET /v2/tickers/{symbol}."""
        clean_symbol = symbol.strip()
        if not clean_symbol:
            raise ValueError("symbol must be non-empty")
        payload = await self._request_json("GET", f"/v2/tickers/{clean_symbol}")
        if not isinstance(payload, dict) or payload.get("success") is not True:
            raise DeltaHttpError(
                f"Malformed /v2/tickers/{clean_symbol} response envelope", status_code=200
            )
        raw_result = payload.get("result")
        if not isinstance(raw_result, dict):
            raise DeltaHttpError(
                f"Malformed /v2/tickers/{clean_symbol} result payload", status_code=200
            )
        try:
            return DeltaTicker.model_validate(raw_result)
        except ValidationError as exc:
            raise DeltaHttpError(
                f"Malformed ticker payload for {clean_symbol}", status_code=200
            ) from exc
