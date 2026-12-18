"""Dynamic Delta India option chain discovery, liquidity filtering, and valuation service."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import asyncio
import logging
import math
import time
from typing import Any, Literal

from app.config import Settings
from app.derivatives.black_scholes import (
    SECONDS_PER_YEAR,
    compute_black_scholes_greeks,
    solve_implied_volatility,
)
from app.derivatives.schemas import (
    OptionContractAnalysis,
    OptionsChainResponse,
    UnderlyingOptionsSummary,
)
from app.exchange.delta_rest import DeltaRestClient, DeltaRestError
from app.exchange.schemas import DeltaProduct, DeltaTicker, InstrumentKind
from app.services.market_data_service import MarketDataService

logger = logging.getLogger(__name__)

_OPTION_KINDS = {InstrumentKind.CALL_OPTION, InstrumentKind.PUT_OPTION}


def _ensure_utc(value: datetime | str | None = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
    else:
        dt = value
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_underlying_symbol(product: DeltaProduct | None) -> str:
    if product is None or product.underlying_asset is None:
        return ""
    raw = product.underlying_asset
    if isinstance(raw, dict):
        sym = raw.get("symbol")
        return str(sym).strip().upper() if sym else ""
    if isinstance(raw, str):
        return raw.strip().upper()
    sym_attr = getattr(raw, "symbol", None)
    return str(sym_attr).strip().upper() if sym_attr else ""


def _opt_float(val: object) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    if isinstance(val, str):
        try:
            f = float(val.strip())
            return f if math.isfinite(f) else None
        except ValueError:
            return None
    return None


def _quote_ts_from_micros(ts_micros: int | None) -> datetime | None:
    if ts_micros is None or ts_micros <= 0:
        return None
    # Delta /v2/tickers timestamps are Unix microseconds (~1.7e15). Reject obvious seconds/ms.
    if ts_micros < 1_000_000_000_000_000:
        return None
    try:
        return datetime.fromtimestamp(ts_micros / 1_000_000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def analyze_option_contract(
    *,
    ticker: DeltaTicker,
    product: DeltaProduct | None,
    now_utc: datetime,
    max_quote_age_seconds: int = 120,
    max_spread_pct: float = 0.25,
    min_oi_contracts: float = 10.0,
    risk_free_rate: float = 0.0,
) -> OptionContractAnalysis:
    """Validate an option contract conservatively and calculate verified Black-Scholes Greeks."""
    eval_utc = _ensure_utc(now_utc)
    rejection_reasons: list[str] = []
    selection_notes: list[str] = []
    risk_notes: list[str] = []

    raw_ct = (ticker.contract_type or "").strip().lower()
    if raw_ct == "call_options" or (
        product is not None and product.instrument_kind == InstrumentKind.CALL_OPTION
    ):
        opt_type: Literal["call", "put"] = "call"
    elif raw_ct == "put_options" or (
        product is not None and product.instrument_kind == InstrumentKind.PUT_OPTION
    ):
        opt_type = "put"
    else:
        opt_type = "put" if ticker.symbol.upper().startswith("P-") else "call"
        rejection_reasons.append(f"Unverified option contract_type '{ticker.contract_type}'")

    strike = ticker.strike_price
    if strike is None or not math.isfinite(strike) or strike <= 0.0:
        strike_val = 0.0
        rejection_reasons.append("Missing or non-positive strike_price")
    else:
        strike_val = float(strike)

    settlement_time: datetime | None = None
    if product is not None and product.settlement_time is not None:
        try:
            settlement_time = _ensure_utc(product.settlement_time)
        except ValueError:
            settlement_time = None
            rejection_reasons.append(
                f"Malformed product settlement_time '{product.settlement_time}'"
            )
    else:
        rejection_reasons.append(
            "Missing verified settlement_time from exchange product catalogue"
        )

    time_to_expiry_years: float | None = None
    time_to_expiry_hours: float | None = None
    if settlement_time is not None:
        secs_to_expiry = (settlement_time - eval_utc).total_seconds()
        time_to_expiry_hours = secs_to_expiry / 3600.0
        if secs_to_expiry <= 0.0:
            rejection_reasons.append("Contract is expired or at settlement")
        else:
            time_to_expiry_years = secs_to_expiry / SECONDS_PER_YEAR
            if time_to_expiry_hours < 24.0:
                risk_notes.append(
                    f"Short expiry ({time_to_expiry_hours:.1f}h remaining): accelerated gamma/theta decay."
                )

    is_tradable = True
    if product is not None:
        tradable_ok = product.check_tradable(as_of=eval_utc)
        is_tradable = tradable_ok
        if not tradable_ok:
            rejection_reasons.append(
                f"Product is not tradable (state='{product.state}', status='{product.trading_status}')"
            )
    else:
        is_tradable = False

    if (
        ticker.product_trading_status is not None
        and ticker.product_trading_status.lower() != "operational"
    ):
        is_tradable = False
        rejection_reasons.append(
            f"Ticker trading status is '{ticker.product_trading_status}'"
        )

    reduce_only = bool(
        ticker.oi_reduce_only_mode
        or (product is not None and bool(getattr(product, "oi_reduce_only_mode", False)))
    )
    if reduce_only:
        rejection_reasons.append("Contract is restricted to reduce-only mode")

    quote_ts = _quote_ts_from_micros(ticker.timestamp)
    quote_age_seconds: float | None = None
    if quote_ts is None:
        rejection_reasons.append("Missing or invalid microsecond quote timestamp")
    else:
        quote_age_seconds = (eval_utc - quote_ts).total_seconds()
        if quote_age_seconds > max_quote_age_seconds:
            rejection_reasons.append(
                f"Quote data is stale ({quote_age_seconds:.1f}s > {max_quote_age_seconds}s max)"
            )
        elif quote_age_seconds < -60.0:
            rejection_reasons.append(
                f"Quote timestamp is in the future relative to server clock ({quote_age_seconds:.1f}s)"
            )

    quotes = ticker.quotes
    best_bid = quotes.best_bid if quotes else None
    best_ask = quotes.best_ask if quotes else None
    bid_size = quotes.bid_size if quotes else None
    ask_size = quotes.ask_size if quotes else None

    mid_price: float | None = None
    spread_abs: float | None = None
    spread_pct: float | None = None

    if best_bid is None or best_ask is None or best_bid <= 0.0 or best_ask <= 0.0:
        rejection_reasons.append("Incomplete two-sided bid/ask order book quote")
    elif best_ask < best_bid:
        rejection_reasons.append(
            f"Inverted bid/ask quote (bid={best_bid}, ask={best_ask})"
        )
    else:
        mid_price = (best_bid + best_ask) / 2.0
        spread_abs = best_ask - best_bid
        spread_pct = spread_abs / mid_price if mid_price > 0.0 else None
        if spread_pct is None or spread_pct > max_spread_pct:
            pct_disp = (spread_pct or 0.0) * 100.0
            rejection_reasons.append(
                f"Bid-ask spread too wide ({pct_disp:.2f}% > {max_spread_pct * 100.0:.1f}% max)"
            )

    oi_val = ticker.oi_contracts if ticker.oi_contracts is not None else ticker.oi
    if oi_val is None or not math.isfinite(oi_val):
        rejection_reasons.append("Missing open interest data")
    elif oi_val < 0.0 or oi_val < min_oi_contracts:
        rejection_reasons.append(
            f"Insufficient open interest ({oi_val:.1f} contracts < {min_oi_contracts:.1f} minimum)"
        )

    raw_mark_iv = (
        quotes.mark_iv
        if quotes is not None and quotes.mark_iv is not None
        else ticker.mark_vol
    )
    mark_iv_status: Literal["exchange_provided", "invalid", "missing"]
    mark_iv: float | None
    if raw_mark_iv is None:
        mark_iv = None
        mark_iv_status = "missing"
    elif not math.isfinite(raw_mark_iv) or raw_mark_iv <= 0.0 or raw_mark_iv > 20.0:
        mark_iv = None
        mark_iv_status = "invalid"
        rejection_reasons.append(f"Invalid exchange mark_iv ({raw_mark_iv!r})")
    else:
        mark_iv = float(raw_mark_iv)
        mark_iv_status = "exchange_provided"

    raw_bid_iv = quotes.bid_iv if quotes else None
    raw_ask_iv = quotes.ask_iv if quotes else None
    bid_iv = (
        float(raw_bid_iv)
        if raw_bid_iv is not None and math.isfinite(raw_bid_iv) and raw_bid_iv > 0.0
        else None
    )
    ask_iv = (
        float(raw_ask_iv)
        if raw_ask_iv is not None and math.isfinite(raw_ask_iv) and raw_ask_iv > 0.0
        else None
    )

    spot_for_bs = ticker.spot_price
    if spot_for_bs is None and ticker.greeks is not None:
        spot_for_bs = ticker.greeks.spot
    if spot_for_bs is not None and (not math.isfinite(spot_for_bs) or spot_for_bs <= 0.0):
        spot_for_bs = None

    model_derived_iv = solve_implied_volatility(
        option_type=opt_type,
        market_price=mid_price,
        spot=spot_for_bs,
        strike=strike if strike and strike > 0 else None,
        time_to_expiry_years=time_to_expiry_years,
        risk_free_rate=risk_free_rate,
    )
    model_iv_status: Literal["solved_from_mid", "unavailable"] = (
        "solved_from_mid" if model_derived_iv is not None else "unavailable"
    )
    if mark_iv is None and model_derived_iv is not None:
        risk_notes.append(
            f"Exchange mark_iv {mark_iv_status}; model-solved IV from mid price is {model_derived_iv * 100:.1f}% "
            "(not exchange-confirmed and not substituted into Greeks)."
        )

    model_greeks = compute_black_scholes_greeks(
        option_type=opt_type,
        spot=spot_for_bs,
        strike=strike if strike and strike > 0 else None,
        time_to_expiry_years=time_to_expiry_years,
        iv=mark_iv,
        risk_free_rate=risk_free_rate,
    )
    iv_source_used_for_greeks: Literal["exchange_mark_iv", "unavailable"] = (
        "exchange_mark_iv"
        if model_greeks.calculation_status == "computed" and mark_iv is not None
        else "unavailable"
    )
    if model_greeks.calculation_status != "computed":
        rejection_reasons.append(
            f"Cannot compute verified Black-Scholes Greeks; missing: {', '.join(model_greeks.missing_inputs)}"
        )
    else:
        assert spot_for_bs is not None and strike_val > 0
        moneyness_pct = ((spot_for_bs - strike_val) / spot_for_bs) * 100.0
        if opt_type == "call":
            state = "ITM" if spot_for_bs > strike_val else ("ATM" if abs(moneyness_pct) < 1.0 else "OTM")
        else:
            state = "ITM" if spot_for_bs < strike_val else ("ATM" if abs(moneyness_pct) < 1.0 else "OTM")
        selection_notes.append(
            f"{state} {opt_type} (spot {spot_for_bs:.2f} vs strike {strike_val:.2f}, Δ={model_greeks.delta:.3f})"
        )
        if (
            model_greeks.theta_per_day is not None
            and mid_price is not None
            and mid_price > 0
        ):
            daily_decay_pct = abs(model_greeks.theta_per_day) / mid_price * 100.0
            if daily_decay_pct >= 5.0:
                risk_notes.append(
                    f"High daily theta decay: {daily_decay_pct:.1f}% of mid price per day."
                )

    if bid_iv is not None and ask_iv is not None and (ask_iv - bid_iv) > 0.15:
        risk_notes.append(
            f"Wide implied volatility quote spread ({(ask_iv - bid_iv) * 100:.1f} vol pts)."
        )

    exchange_greeks: dict[str, float | None] | None = None
    if ticker.greeks is not None:
        exchange_greeks = {
            "delta": ticker.greeks.delta,
            "gamma": ticker.greeks.gamma,
            "theta": ticker.greeks.theta,
            "vega": ticker.greeks.vega,
            "rho": ticker.greeks.rho,
            "spot": ticker.greeks.spot,
        }

    contract_value = _opt_float(
        ticker.contract_value
        if ticker.contract_value is not None
        else (product.contract_value if product is not None else None)
    )
    if contract_value is None or not math.isfinite(contract_value) or contract_value <= 0.0:
        rejection_reasons.append("Missing or invalid contract_value specification")
    tick_size = _opt_float(
        ticker.tick_size
        if ticker.tick_size is not None
        else (product.tick_size if product is not None else None)
    )
    if tick_size is None or not math.isfinite(tick_size) or tick_size <= 0.0:
        rejection_reasons.append("Missing or invalid tick_size specification")
    underlying_sym = (
        (ticker.underlying_asset_symbol or "").strip().upper()
        or _extract_underlying_symbol(product)
        or "UNKNOWN"
    )

    eligibility_status: Literal["eligible", "rejected"] = (
        "eligible" if not rejection_reasons else "rejected"
    )

    return OptionContractAnalysis(
        symbol=ticker.symbol,
        product_id=ticker.product_id or (product.id if product else None),
        underlying_symbol=underlying_sym,
        option_type=opt_type,
        strike_price=strike_val,
        settlement_time=settlement_time,
        time_to_expiry_hours=time_to_expiry_hours,
        contract_value=contract_value,
        tick_size=tick_size,
        spot_price=spot_for_bs,
        mark_price=ticker.mark_price,
        best_bid=best_bid,
        best_ask=best_ask,
        bid_size=bid_size,
        ask_size=ask_size,
        mid_price=mid_price,
        spread_abs=spread_abs,
        spread_pct=spread_pct,
        mark_iv=mark_iv,
        mark_iv_status=mark_iv_status,
        model_derived_iv=model_derived_iv,
        model_iv_status=model_iv_status,
        iv_source_used_for_greeks=iv_source_used_for_greeks,
        bid_iv=bid_iv,
        ask_iv=ask_iv,
        volume=ticker.volume,
        open_interest=ticker.oi,
        oi_contracts=ticker.oi_contracts,
        oi_value_usd=ticker.oi_value_usd,
        quote_timestamp=quote_ts,
        quote_age_seconds=quote_age_seconds,
        exchange_greeks=exchange_greeks,
        model_greeks=model_greeks,
        is_tradable=is_tradable,
        oi_reduce_only_mode=reduce_only,
        eligibility_status=eligibility_status,
        rejection_reasons=rejection_reasons,
        selection_notes=selection_notes,
        risk_notes=risk_notes,
    )


class OptionsAnalyticsService:
    """Dynamic Delta Exchange India options discovery, validation, and screening service."""

    def __init__(
        self,
        *,
        settings: Settings,
        rest_client: DeltaRestClient | None = None,
        market_data_service: MarketDataService | None = None,
        utc_now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._market_data_service = market_data_service
        self._rest_client = rest_client or (
            market_data_service.rest_client if market_data_service is not None else None
        )
        self._owns_rest_client = False
        self._utc_now = utc_now_fn or (lambda: datetime.now(timezone.utc))

    def _get_rest_client(self) -> DeltaRestClient:
        if self._rest_client is not None:
            return self._rest_client
        self._rest_client = DeltaRestClient(
            base_url=self._settings.delta_rest_base_url,
            timeout=self._settings.delta_rest_timeout_seconds,
        )
        self._owns_rest_client = True
        return self._rest_client

    async def aclose(self) -> None:
        """Close internally owned DeltaRestClient HTTP pool on application shutdown."""
        if self._owns_rest_client and self._rest_client is not None:
            await self._rest_client.aclose()
            self._rest_client = None
            self._owns_rest_client = False

    _PRODUCTS_TTL_SECONDS = 300.0
    _PRODUCTS_MAX_STALE_SECONDS = 1800.0

    async def _fetch_option_products_map(self) -> dict[str, DeltaProduct]:
        """Option product catalogue, cached for 5 minutes (single-flight refresh).

        The full /v2/products catalogue is large; re-downloading it on every chain
        request wasted bandwidth and Delta rate-limit quota. If a refresh fails, a
        cached copy up to 30 minutes old is served rather than failing the request.
        """
        cache = getattr(self, "_products_cache", None)
        now = time.monotonic()
        if cache is not None and now - cache[0] < self._PRODUCTS_TTL_SECONDS:
            return cache[1]
        lock = getattr(self, "_products_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._products_lock = lock
        async with lock:
            cache = getattr(self, "_products_cache", None)
            now = time.monotonic()
            if cache is not None and now - cache[0] < self._PRODUCTS_TTL_SECONDS:
                return cache[1]
            client = self._get_rest_client()
            try:
                cached_fetch = getattr(client, "get_products_cached", None)
                if cached_fetch is not None:
                    products = await cached_fetch(contract_types=("call_options", "put_options"))
                else:
                    products = await client.get_all_products()
            except Exception:
                if cache is not None and now - cache[0] < self._PRODUCTS_MAX_STALE_SECONDS:
                    logger.warning("Option product refresh failed; serving cached catalogue")
                    return cache[1]
                raise
            mapping = {p.symbol: p for p in products if p.instrument_kind in _OPTION_KINDS}
            self._products_cache = (time.monotonic(), mapping)
            return mapping

    async def list_underlyings(self) -> list[UnderlyingOptionsSummary]:
        """Discover all active option underlyings and available settlement dates dynamically.

        Uses the unfiltered /v2/tickers endpoint and filters option contracts locally to avoid
        intermittent Delta India bad_schema errors on multi-value query filters.
        """
        client = self._get_rest_client()
        products_by_sym = await self._fetch_option_products_map()
        tickers = await client.get_tickers()
        now_utc = _ensure_utc(self._utc_now())

        grouped_expiries: dict[str, set[datetime]] = {}
        grouped_counts: dict[str, int] = {}
        grouped_spot: dict[str, float] = {}

        for ticker in tickers:
            product = products_by_sym.get(ticker.symbol)
            ct = (ticker.contract_type or "").strip().lower()
            if ct not in {"call_options", "put_options"} and product is None:
                continue
            if product is None or not product.check_tradable(as_of=now_utc):
                continue
            exp_dt: datetime | None = None
            if product.settlement_time is not None:
                try:
                    exp_dt = _ensure_utc(product.settlement_time)
                except ValueError:
                    exp_dt = None
            if exp_dt is None or exp_dt <= now_utc:
                continue
            underlying = (
                (ticker.underlying_asset_symbol or "").strip().upper()
                or _extract_underlying_symbol(product)
            )
            if not underlying:
                continue
            grouped_counts[underlying] = grouped_counts.get(underlying, 0) + 1
            grouped_expiries.setdefault(underlying, set()).add(exp_dt)
            if ticker.spot_price is not None and underlying not in grouped_spot:
                grouped_spot[underlying] = ticker.spot_price

        summaries: list[UnderlyingOptionsSummary] = []
        for underlying in sorted(grouped_counts):
            summaries.append(
                UnderlyingOptionsSummary(
                    underlying_symbol=underlying,
                    contract_count=grouped_counts[underlying],
                    expiries=sorted(grouped_expiries.get(underlying, set())),
                    spot_price=grouped_spot.get(underlying),
                )
            )
        return summaries

    async def analyze_chain(
        self,
        *,
        underlying_symbol: str,
        expiry: datetime | None = None,
        option_type: Literal["call", "put"] | None = None,
        eligible_only: bool = False,
        include_underlying_strategy: bool = True,
        limit: int = 100,
    ) -> OptionsChainResponse:
        """Fetch live option tickers & catalogue specs, then evaluate every contract safely."""
        clean_underlying = underlying_symbol.strip().upper()
        now_utc = _ensure_utc(self._utc_now())
        target_expiry = _ensure_utc(expiry) if expiry is not None else None

        try:
            client = self._get_rest_client()
            products_by_sym = await self._fetch_option_products_map()
            try:
                tickers = await client.get_tickers(
                    contract_types=["call_options", "put_options"],
                    underlying_asset_symbols=[clean_underlying],
                )
            except DeltaRestError as filter_exc:
                if getattr(filter_exc, "error_code", None) != "bad_schema":
                    raise
                tickers = await client.get_tickers()
        except DeltaRestError as exc:
            logger.warning("Options chain fetch failed for %s: %s", clean_underlying, exc)
            return OptionsChainResponse(
                underlying_symbol=clean_underlying,
                generated_at=now_utc,
                selected_expiry=target_expiry,
                data_source_status="error",
                error_message=str(exc),
            )

        matching_tickers: list[tuple[DeltaTicker, DeltaProduct | None]] = []
        expiries_set: set[datetime] = set()
        spot_price: float | None = None

        for ticker in tickers:
            product = products_by_sym.get(ticker.symbol)
            raw_ct = (ticker.contract_type or "").strip().lower()
            is_option = (
                product.instrument_kind in {InstrumentKind.CALL_OPTION, InstrumentKind.PUT_OPTION}
                if product is not None
                else raw_ct in {"call_options", "put_options"}
            )
            if not is_option:
                continue
            ticker_underlying = (
                (ticker.underlying_asset_symbol or "").strip().upper()
                or _extract_underlying_symbol(product)
            )
            if not ticker_underlying or ticker_underlying != clean_underlying:
                continue
            if spot_price is None and ticker.spot_price is not None:
                spot_price = ticker.spot_price
            if product is not None and product.settlement_time is not None:
                try:
                    exp_dt = _ensure_utc(product.settlement_time)
                except ValueError:
                    exp_dt = None
                if exp_dt is not None and exp_dt > now_utc:
                    expiries_set.add(exp_dt)
            matching_tickers.append((ticker, product))

        available_expiries = sorted(expiries_set)
        selected_expiry = target_expiry or (available_expiries[0] if available_expiries else None)

        analyzed: list[OptionContractAnalysis] = []
        for ticker, product in matching_tickers:
            if selected_expiry is not None:
                prod_exp: datetime | None = None
                if product is not None and product.settlement_time is not None:
                    try:
                        prod_exp = _ensure_utc(product.settlement_time)
                    except ValueError:
                        prod_exp = None
                if prod_exp is None or abs((prod_exp - selected_expiry).total_seconds()) > 60:
                    continue

            analysis = analyze_option_contract(
                ticker=ticker,
                product=product,
                now_utc=now_utc,
                max_quote_age_seconds=self._settings.options_max_quote_age_seconds,
                max_spread_pct=self._settings.options_max_spread_pct,
                min_oi_contracts=self._settings.options_min_oi_contracts,
                risk_free_rate=self._settings.options_risk_free_rate,
            )
            if option_type is not None and analysis.option_type != option_type:
                continue
            analyzed.append(analysis)

        analyzed.sort(key=lambda c: (c.strike_price, c.option_type))
        eligible_count = sum(1 for c in analyzed if c.eligibility_status == "eligible")
        rejected_count = len(analyzed) - eligible_count

        if eligible_only:
            analyzed = [c for c in analyzed if c.eligibility_status == "eligible"]
        analyzed = analyzed[:limit]

        underlying_context: dict[str, Any] | None = None
        if include_underlying_strategy and self._market_data_service is not None:
            candidate_perp = f"{clean_underlying}USD"
            if candidate_perp in self._market_data_service.subscribed_symbols:
                setup = await self._market_data_service.evaluate_strategy(
                    candidate_perp,
                    evaluation_time=now_utc,
                    persist_evaluation=False,
                )
                underlying_context = {
                    "instrument": setup.instrument,
                    "market_type": setup.market_type.value,
                    "is_underlying_only": True,
                    "direction": setup.direction,
                    "data_quality_valid": setup.data_quality.is_valid,
                    "rejection_reasons": list(setup.rejection_reasons),
                    "setup_timestamp": setup.setup_timestamp.isoformat(),
                }

        return OptionsChainResponse(
            underlying_symbol=clean_underlying,
            generated_at=now_utc,
            selected_expiry=selected_expiry,
            available_expiries=available_expiries,
            spot_price=spot_price,
            underlying_strategy_context=underlying_context,
            contracts=analyzed,
            eligible_count=eligible_count,
            rejected_count=rejected_count,
            data_source_status="available" if matching_tickers else "unavailable",
            error_message=(
                None
                if matching_tickers
                else f"No option contracts found for underlying '{clean_underlying}'"
            ),
        )

    async def analyze_single_contract(self, symbol: str) -> OptionContractAnalysis | None:
        """Retrieve and validate one specific option contract ticker dynamically."""
        clean_sym = symbol.strip()
        client = self._get_rest_client()
        products_by_sym = await self._fetch_option_products_map()
        ticker = await client.get_ticker(clean_sym)
        if ticker is None:
            return None
        return analyze_option_contract(
            ticker=ticker,
            product=products_by_sym.get(ticker.symbol),
            now_utc=_ensure_utc(self._utc_now()),
            max_quote_age_seconds=self._settings.options_max_quote_age_seconds,
            max_spread_pct=self._settings.options_max_spread_pct,
            min_oi_contracts=self._settings.options_min_oi_contracts,
            risk_free_rate=self._settings.options_risk_free_rate,
        )
