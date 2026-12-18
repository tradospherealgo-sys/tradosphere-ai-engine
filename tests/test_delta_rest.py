from datetime import datetime, timedelta, timezone
import json

import httpx
import pytest

from app.exchange.delta_rest import (
    DeltaClientClosedError,
    DeltaExchangeError,
    DeltaHttpError,
    DeltaPaginationError,
    DeltaRateLimitError,
    DeltaRestClient,
    DeltaTimeoutError,
    DeltaTransportError,
)
from app.exchange.schemas import DeltaProduct, InstrumentKind


def _make_product(
    product_id: int,
    symbol: str,
    contract_type: str,
    *,
    state: str = "live",
    trading_status: str | None = "operational",
    settlement_time: str | None = None,
    disruption_reason: str | None = None,
    product_specs: dict | None = None,
    extra_fields: dict | None = None,
) -> dict:
    item: dict = {
        "id": product_id,
        "symbol": symbol,
        "contract_type": contract_type,
        "state": state,
        "trading_status": trading_status,
        "settlement_time": settlement_time,
        "disruption_reason": disruption_reason,
        "strike_price": None,
    }
    if product_specs is not None:
        item["product_specs"] = product_specs
    if extra_fields:
        item.update(extra_fields)
    return item


@pytest.mark.asyncio
async def test_products_pagination_deduplication_classification_and_extra_fields() -> None:
    calls: list[httpx.URL] = []
    future_expiry = (datetime.now(timezone.utc) + timedelta(days=30)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        after = request.url.params.get("after")
        if after is None:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": [
                        _make_product(
                            1,
                            "BTCUSD",
                            "perpetual_futures",
                            extra_fields={"custom_exchange_flag": "beta_v2"},
                        ),
                        _make_product(
                            2,
                            "BTC-261225",
                            "futures",
                            state="upcoming",
                            trading_status="halted",
                            settlement_time=future_expiry,
                        ),
                    ],
                    "meta": {"after": "cursor_2", "before": None, "limit": 2},
                },
            )
        if after == "cursor_2":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": [
                        # Duplicate ID 1 returned across shifted cursor page should be deduplicated
                        _make_product(1, "BTCUSD", "perpetual_futures"),
                        _make_product(
                            3,
                            "C-BTC-90000-261225",
                            "call_options",
                            settlement_time=future_expiry,
                        ),
                        _make_product(
                            4,
                            "P-BTC-80000-261225",
                            "put_options",
                            trading_status=None,
                            settlement_time=future_expiry,
                        ),
                        _make_product(5, "BTC_USDT", "spot"),
                        _make_product(6, "MYSTERY-1", "exotic_swap"),
                    ],
                    "meta": {"after": None, "before": "cursor_1", "limit": 2},
                },
            )
        return httpx.Response(404, json={"success": False})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = DeltaRestClient(client=http_client)
        products = await client.get_all_products(page_size=2)

    assert len(calls) == 2
    assert [p.id for p in products] == [1, 2, 3, 4, 5, 6]

    by_symbol = {p.symbol: p for p in products}
    assert by_symbol["BTCUSD"].instrument_kind == InstrumentKind.PERPETUAL
    assert by_symbol["BTCUSD"].is_tradable is True
    assert by_symbol["BTCUSD"].model_extra["custom_exchange_flag"] == "beta_v2"

    assert by_symbol["BTC-261225"].instrument_kind == InstrumentKind.DATED_FUTURE
    assert by_symbol["BTC-261225"].is_tradable is False

    assert by_symbol["C-BTC-90000-261225"].instrument_kind == InstrumentKind.CALL_OPTION
    assert by_symbol["C-BTC-90000-261225"].is_tradable is True
    assert by_symbol["P-BTC-80000-261225"].instrument_kind == InstrumentKind.PUT_OPTION
    assert by_symbol["P-BTC-80000-261225"].is_tradable is False

    assert by_symbol["BTC_USDT"].instrument_kind == InstrumentKind.SPOT
    assert by_symbol["MYSTERY-1"].instrument_kind == InstrumentKind.UNKNOWN
    assert by_symbol["MYSTERY-1"].is_tradable is False


def test_conservative_product_tradability_rules() -> None:
    as_of = datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc)

    disrupted = DeltaProduct.model_validate(
        _make_product(10, "ETHUSD", "perpetual_futures", disruption_reason="maintenance")
    )
    assert disrupted.check_tradable(as_of=as_of) is False

    reduce_only = DeltaProduct.model_validate(
        _make_product(
            11,
            "SOLUSD",
            "perpetual_futures",
            product_specs={"only_reduce_only_orders_allowed": True},
        )
    )
    assert reduce_only.check_tradable(as_of=as_of) is False

    ambiguous_reduce_only = DeltaProduct.model_validate(
        _make_product(
            12,
            "ADAUSD",
            "perpetual_futures",
            product_specs={"only_reduce_only_orders_allowed": "unknown"},
        )
    )
    assert ambiguous_reduce_only.check_tradable(as_of=as_of) is False

    expired_option = DeltaProduct.model_validate(
        _make_product(
            13,
            "C-BTC-90000-151226",
            "call_options",
            settlement_time="2026-12-15T14:00:00Z",
        )
    )
    assert expired_option.check_tradable(as_of=as_of) is False

    missing_expiry_future = DeltaProduct.model_validate(
        _make_product(14, "BTC-FUT", "futures", settlement_time=None)
    )
    assert missing_expiry_future.check_tradable(as_of=as_of) is False

    bad_expiry_format = DeltaProduct.model_validate(
        _make_product(15, "BTC-FUT-2", "futures", settlement_time="not-a-date")
    )
    assert bad_expiry_format.check_tradable(as_of=as_of) is False

    valid_future = DeltaProduct.model_validate(
        _make_product(
            16,
            "BTC-FUT-3",
            "futures",
            settlement_time="2026-12-20T12:00:00Z",
            product_specs={"only_reduce_only_orders_allowed": False},
        )
    )
    assert valid_future.check_tradable(as_of=as_of) is True


@pytest.mark.asyncio
async def test_pagination_repeated_cursor_empty_page_and_exhaustion() -> None:
    def repeated_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "result": [_make_product(1, "XRPUSD", "perpetual_futures")],
                "meta": {"after": "stuck_cursor", "before": None},
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(repeated_handler)
    ) as http_client:
        client = DeltaRestClient(client=http_client)
        with pytest.raises(DeltaPaginationError, match="Repeated pagination cursor"):
            await client.get_all_products(page_size=1)

    empty_calls = 0

    def empty_page_handler(_: httpx.Request) -> httpx.Response:
        nonlocal empty_calls
        empty_calls += 1
        return httpx.Response(
            200,
            json={"success": True, "result": [], "meta": {"after": "next_unused"}},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(empty_page_handler)
    ) as http_client:
        client = DeltaRestClient(client=http_client)
        products = await client.get_all_products(page_size=10)
    assert empty_calls == 1
    assert products == []

    page_num = 0

    def infinite_pages_handler(_: httpx.Request) -> httpx.Response:
        nonlocal page_num
        page_num += 1
        return httpx.Response(
            200,
            json={
                "success": True,
                "result": [_make_product(page_num, f"SYM{page_num}", "perpetual_futures")],
                "meta": {"after": f"cursor_{page_num}"},
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(infinite_pages_handler)
    ) as http_client:
        client = DeltaRestClient(client=http_client)
        with pytest.raises(DeltaPaginationError, match="Exceeded max_pages"):
            await client.get_all_products(page_size=1, max_pages=3)
    assert page_num == 3


@pytest.mark.asyncio
async def test_client_lifecycle_injected_base_url_and_closed_guard() -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={"current_quota": 1, "remaining_time_in_milliseconds": 299000},
        )

    async with httpx.AsyncClient(
        base_url="https://cdn-ind.testnet.deltaex.org",
        transport=httpx.MockTransport(handler),
    ) as injected:
        client = DeltaRestClient(client=injected)
        quota = await client.get_rate_limit_quota()
        assert quota.current_quota == 1
        await client.aclose()
        assert injected.is_closed is False
        with pytest.raises(DeltaClientClosedError):
            await client.get_rate_limit_quota()

    assert requested_urls == ["https://cdn-ind.testnet.deltaex.org/v2/rate_limits/quota"]

    owned_client = DeltaRestClient(base_url="https://api.india.delta.exchange")
    async with owned_client:
        assert owned_client._client.is_closed is False
    assert owned_client._client.is_closed is True
    with pytest.raises(DeltaClientClosedError):
        await owned_client.get_rate_limit_quota()


@pytest.mark.asyncio
async def test_historical_candles_quota_and_float_timestamp_rejection() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/history/candles":
            assert request.url.params["symbol"] == "XRPUSD"
            assert request.url.params["resolution"] == "5m"
            assert request.url.params["start"] == "1797339900"
            assert request.url.params["end"] == "1797340500"
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": [
                        {
                            "time": 1797340200,
                            "open": 0.75,
                            "high": 0.76,
                            "low": 0.74,
                            "close": 0.755,
                            "volume": 1200.0,
                        }
                    ],
                },
            )
        if request.url.path == "/v2/rate_limits/quota":
            return httpx.Response(
                200,
                json={"current_quota": 6, "remaining_time_in_milliseconds": 250000},
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = DeltaRestClient(client=http_client)
        candles = await client.get_historical_candles(
            symbol="XRPUSD",
            resolution="5m",
            start=datetime(2026, 12, 15, 13, 5, tzinfo=timezone.utc),
            end=datetime(2026, 12, 15, 13, 15, tzinfo=timezone.utc),
        )
        quota = await client.get_rate_limit_quota()
        with pytest.raises(ValueError, match="not float"):
            await client.get_historical_candles(
                symbol="XRPUSD",
                resolution="5m",
                start=1797339900.5,  # type: ignore[arg-type]
                end=1797340500,
            )

    assert len(candles) == 1
    assert candles[0].time == 1797340200
    assert candles[0].close == 0.755
    assert quota.current_quota == 6
    assert quota.remaining_time_in_milliseconds == 250000


@pytest.mark.asyncio
async def test_http_429_preserves_error_code_without_retry() -> None:
    attempts = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            429,
            headers={"X-RATE-LIMIT-RESET": "12500"},
            json={"success": False, "error": {"code": "rate_limit_exceeded"}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = DeltaRestClient(
            client=http_client, max_retries=3, retry_backoff_seconds=0.0
        )
        with pytest.raises(DeltaRateLimitError) as exc_info:
            await client.get_rate_limit_quota()

    assert attempts == 1
    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after_ms == 12500
    assert exc_info.value.error_code == "rate_limit_exceeded"


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [500, 502, 503, 504])
async def test_transient_http_statuses_retry_bounded_with_deterministic_jitter(
    status_code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr("app.exchange.delta_rest.asyncio.sleep", fake_sleep)

    attempts = 0

    def recovering_handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(status_code, text="transient upstream error")
        return httpx.Response(
            200,
            json={"current_quota": 3, "remaining_time_in_milliseconds": 299000},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(recovering_handler)
    ) as http_client:
        client = DeltaRestClient(
            client=http_client,
            max_retries=2,
            retry_backoff_seconds=0.2,
            jitter_factor=0.5,
            jitter_fn=lambda max_j: max_j,
        )
        quota = await client.get_rate_limit_quota()

    assert attempts == 3
    assert quota.current_quota == 3
    # Attempt 0: 0.2 + 0.1 = 0.3; Attempt 1: 0.4 + 0.2 = 0.6
    assert sleep_calls == [pytest.approx(0.3), pytest.approx(0.6)]

    failing_attempts = 0

    def always_transient(_: httpx.Request) -> httpx.Response:
        nonlocal failing_attempts
        failing_attempts += 1
        return httpx.Response(status_code, text="still failing")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(always_transient)
    ) as http_client:
        client = DeltaRestClient(
            client=http_client, max_retries=2, retry_backoff_seconds=0.0
        )
        with pytest.raises(DeltaHttpError) as exc_info:
            await client.get_rate_limit_quota()

    assert failing_attempts == 3
    assert exc_info.value.status_code == status_code


@pytest.mark.asyncio
async def test_timeout_and_transport_retries_bounded() -> None:
    timeout_attempts = 0

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal timeout_attempts
        timeout_attempts += 1
        raise httpx.ReadTimeout("timed out", request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(timeout_handler)
    ) as http_client:
        client = DeltaRestClient(
            client=http_client, timeout=1.0, max_retries=2, retry_backoff_seconds=0.0
        )
        with pytest.raises(DeltaTimeoutError):
            await client.get_products_page()

    assert timeout_attempts == 3

    transport_attempts = 0

    def connect_handler(request: httpx.Request) -> httpx.Response:
        nonlocal transport_attempts
        transport_attempts += 1
        raise httpx.ConnectError("connection refused", request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(connect_handler)
    ) as http_client:
        client = DeltaRestClient(
            client=http_client, max_retries=2, retry_backoff_seconds=0.0
        )
        with pytest.raises(DeltaTransportError):
            await client.get_products_page()

    assert transport_attempts == 3


@pytest.mark.asyncio
async def test_malformed_candles_invariants_and_exchange_error_formats() -> None:
    def non_json_200(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not-valid-json")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(non_json_200)
    ) as http_client:
        client = DeltaRestClient(client=http_client, retry_backoff_seconds=0.0)
        with pytest.raises(DeltaHttpError, match="Malformed JSON"):
            await client.get_products_page()

    def bad_ohlc_candles(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps(
                {
                    "success": True,
                    "result": [
                        {
                            "time": 1797340200,
                            "open": 1.0,
                            "high": 0.8,  # high < low
                            "low": 0.9,
                            "close": 1.0,
                            "volume": 10.0,
                        }
                    ],
                }
            ),
            headers={"content-type": "application/json"},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(bad_ohlc_candles)
    ) as http_client:
        client = DeltaRestClient(client=http_client, retry_backoff_seconds=0.0)
        with pytest.raises(DeltaHttpError, match="Malformed candle fields"):
            await client.get_historical_candles(
                symbol="XRPUSD", resolution="5m", start=1797339900, end=1797340500
            )

    def flat_403_error(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={
                "error": "UnauthorizedApiAccess",
                "message": "Api Key not authorised to access this endpoint",
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(flat_403_error)
    ) as http_client:
        client = DeltaRestClient(client=http_client, retry_backoff_seconds=0.0)
        with pytest.raises(DeltaExchangeError) as exc_info:
            await client.get_products_page()

    assert exc_info.value.error_code == "UnauthorizedApiAccess"
    assert exc_info.value.status_code == 403

    def http_200_success_false(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": False, "error": {"code": "invalid_request"}},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(http_200_success_false)
    ) as http_client:
        client = DeltaRestClient(client=http_client, retry_backoff_seconds=0.0)
        with pytest.raises(DeltaExchangeError) as exc_info_200:
            await client.get_rate_limit_quota()

    assert exc_info_200.value.error_code == "invalid_request"
    assert exc_info_200.value.status_code == 200
