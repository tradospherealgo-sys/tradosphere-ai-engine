"""Bounded stream buffer tracking provisional WebSocket candles and REST backfill."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
from typing import Literal

from app.exchange.delta_rest import DeltaRateLimitError, DeltaRestClient
from app.market_data.normalizer import (
    NormalizedCandle,
    NormalizedWsCandle,
    RESOLUTION_SECONDS,
    SupportedResolution,
    microseconds_to_utc,
    normalize_rest_candles,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class StreamCandleEntry:
    """Single candle in a bounded stream buffer with confirmation status."""

    candle: NormalizedCandle
    is_confirmed: bool
    last_ws_update_us: int | None = None


@dataclass(frozen=True, slots=True)
class EvictionEvent:
    """Observable record emitted when bounded buffer capacity evicts state."""

    timestamp: datetime
    was_confirmed: bool
    was_pending_confirmation: bool
    was_missing: bool


@dataclass(frozen=True, slots=True)
class WsIngestResult:
    """Outcome of ingesting a single WebSocket candle update."""

    status: Literal["accepted", "duplicate", "out_of_order", "ignored_already_confirmed"]
    boundary_advanced: bool = False
    advanced_from: datetime | None = None
    gap_timestamps: tuple[datetime, ...] = ()


@dataclass
class _StreamState:
    symbol: str
    resolution: SupportedResolution
    max_candles: int
    entries: dict[datetime, StreamCandleEntry] = field(default_factory=dict)
    active_cst_us: int | None = None
    last_ts_us: int | None = None
    pending_confirmation: set[datetime] = field(default_factory=set)
    missing_timestamps: set[datetime] = field(default_factory=set)
    duplicate_updates: int = 0
    out_of_order_updates: int = 0
    evicted_confirmed: int = 0
    evicted_unconfirmed: int = 0
    evicted_missing: int = 0
    eviction_events: deque[EvictionEvent] = field(default_factory=lambda: deque(maxlen=200))

    def trim(self) -> None:
        if len(self.entries) > self.max_candles:
            ordered_keys = sorted(self.entries)
            excess = len(ordered_keys) - self.max_candles
            for key in ordered_keys[:excess]:
                entry = self.entries.pop(key)
                was_pending = key in self.pending_confirmation
                was_missing = key in self.missing_timestamps
                self.pending_confirmation.discard(key)
                self.missing_timestamps.discard(key)

                if entry.is_confirmed:
                    self.evicted_confirmed += 1
                else:
                    self.evicted_unconfirmed += 1
                if was_missing:
                    self.evicted_missing += 1

                if not entry.is_confirmed or was_pending or was_missing:
                    logger.warning(
                        "Evicted unconfirmed/unresolved candle state at %s for %s %s "
                        "(confirmed=%s, pending=%s, missing=%s)",
                        key.isoformat(),
                        self.symbol,
                        self.resolution,
                        entry.is_confirmed,
                        was_pending,
                        was_missing,
                    )
                self.eviction_events.append(
                    EvictionEvent(
                        timestamp=key,
                        was_confirmed=entry.is_confirmed,
                        was_pending_confirmation=was_pending,
                        was_missing=was_missing,
                    )
                )

        # Also bound standalone gap/pending sets so long outages never grow memory unboundedly.
        max_tracking = self.max_candles * 2
        if len(self.missing_timestamps) > max_tracking:
            oldest_missing = sorted(self.missing_timestamps)[
                : len(self.missing_timestamps) - max_tracking
            ]
            for key in oldest_missing:
                self.missing_timestamps.discard(key)
                was_pending = key in self.pending_confirmation
                self.pending_confirmation.discard(key)
                self.evicted_missing += 1
                logger.warning(
                    "Evicted unresolved missing timestamp %s for %s %s due to tracking cap",
                    key.isoformat(),
                    self.symbol,
                    self.resolution,
                )
                self.eviction_events.append(
                    EvictionEvent(
                        timestamp=key,
                        was_confirmed=False,
                        was_pending_confirmation=was_pending,
                        was_missing=True,
                    )
                )


class CandleStreamManager:
    """Tracks provisional WebSocket candles and confirms/backfills via REST.

    WebSocket updates always remain provisional (`is_complete=False`,
    `is_confirmed=False`), even after candle-boundary advancement, until
    independently confirmed by REST `/v2/history/candles`.
    """

    def __init__(
        self,
        *,
        rest_client: DeltaRestClient | None = None,
        max_candles_per_stream: int = 500,
    ) -> None:
        if max_candles_per_stream <= 0:
            raise ValueError("max_candles_per_stream must be positive")
        self._rest_client = rest_client
        self.max_candles_per_stream = max_candles_per_stream
        self._streams: dict[tuple[str, SupportedResolution], _StreamState] = {}

    def _get_or_create_stream(
        self, symbol: str, resolution: SupportedResolution
    ) -> _StreamState:
        key = (symbol, resolution)
        state = self._streams.get(key)
        if state is None:
            state = _StreamState(
                symbol=symbol,
                resolution=resolution,
                max_candles=self.max_candles_per_stream,
            )
            self._streams[key] = state
        return state

    def ingest_ws_candle(self, ws_candle: NormalizedWsCandle) -> WsIngestResult:
        """Ingest a provisional WebSocket candle update with dedup & order checks."""
        state = self._get_or_create_stream(ws_candle.symbol, ws_candle.resolution)
        interval_us = RESOLUTION_SECONDS[ws_candle.resolution] * 1_000_000

        boundary_advanced = False
        advanced_from: datetime | None = None
        detected_gaps: list[datetime] = []

        if state.active_cst_us is not None:
            if ws_candle.candle_start_us < state.active_cst_us:
                state.out_of_order_updates += 1
                logger.warning(
                    "Ignoring out-of-order WS candle bucket %s (%s %s < active %s)",
                    ws_candle.timestamp.isoformat(),
                    ws_candle.symbol,
                    ws_candle.resolution,
                    microseconds_to_utc(state.active_cst_us).isoformat(),
                )
                return WsIngestResult(status="out_of_order")

            if ws_candle.candle_start_us == state.active_cst_us:
                if state.last_ts_us is not None:
                    if ws_candle.update_timestamp_us == state.last_ts_us:
                        state.duplicate_updates += 1
                        return WsIngestResult(status="duplicate")
                    if ws_candle.update_timestamp_us < state.last_ts_us:
                        state.out_of_order_updates += 1
                        logger.warning(
                            "Ignoring out-of-order WS tick ts=%d (< %d) for %s %s",
                            ws_candle.update_timestamp_us,
                            state.last_ts_us,
                            ws_candle.symbol,
                            ws_candle.resolution,
                        )
                        return WsIngestResult(status="out_of_order")
                state.last_ts_us = ws_candle.update_timestamp_us
            else:
                # Candle boundary advanced; mark prior bucket as pending REST confirmation
                # without assuming it is complete.
                boundary_advanced = True
                advanced_from = microseconds_to_utc(state.active_cst_us)
                state.pending_confirmation.add(advanced_from)

                gap_us = state.active_cst_us + interval_us
                while gap_us < ws_candle.candle_start_us:
                    gap_dt = microseconds_to_utc(gap_us)
                    state.missing_timestamps.add(gap_dt)
                    state.pending_confirmation.add(gap_dt)
                    detected_gaps.append(gap_dt)
                    gap_us += interval_us

                if detected_gaps:
                    logger.warning(
                        "Detected %d missed WS candle intervals for %s %s between %s and %s",
                        len(detected_gaps),
                        ws_candle.symbol,
                        ws_candle.resolution,
                        advanced_from.isoformat(),
                        ws_candle.timestamp.isoformat(),
                    )

                state.active_cst_us = ws_candle.candle_start_us
                state.last_ts_us = ws_candle.update_timestamp_us
        else:
            state.active_cst_us = ws_candle.candle_start_us
            state.last_ts_us = ws_candle.update_timestamp_us

        existing = state.entries.get(ws_candle.timestamp)
        if existing is not None and existing.is_confirmed:
            return WsIngestResult(
                status="ignored_already_confirmed",
                boundary_advanced=boundary_advanced,
                advanced_from=advanced_from,
                gap_timestamps=tuple(detected_gaps),
            )

        provisional = NormalizedCandle(
            symbol=ws_candle.symbol,
            resolution=ws_candle.resolution,
            timestamp=ws_candle.timestamp,
            close_time=ws_candle.close_time,
            open=ws_candle.open,
            high=ws_candle.high,
            low=ws_candle.low,
            close=ws_candle.close,
            volume=ws_candle.volume,
            is_complete=False,
            is_future=False,
        )
        state.entries[ws_candle.timestamp] = StreamCandleEntry(
            candle=provisional,
            is_confirmed=False,
            last_ws_update_us=ws_candle.update_timestamp_us,
        )
        state.missing_timestamps.discard(ws_candle.timestamp)
        state.trim()

        return WsIngestResult(
            status="accepted",
            boundary_advanced=boundary_advanced,
            advanced_from=advanced_from,
            gap_timestamps=tuple(detected_gaps),
        )

    @staticmethod
    def _should_preserve_provisional_ws(
        existing: StreamCandleEntry | None,
    ) -> bool:
        """Preserve live provisional WebSocket candles against incomplete REST snapshots.

        Because Delta REST /v2/history/candles does not expose per-update tick
        timestamps and local wall-clock time is not comparable to exchange server
        timestamps, freshness of an incomplete REST bar cannot be proven over an
        active provisional WebSocket candle. We preserve the WS price data and
        request further REST confirmation once the interval closes.
        """
        if existing is None:
            return False
        if existing.is_confirmed:
            return True
        return existing.last_ws_update_us is not None

    async def backfill_and_confirm(
        self,
        *,
        symbol: str,
        resolution: SupportedResolution,
        start: datetime | int,
        end: datetime | int,
        as_of: datetime | int | None = None,
    ) -> list[NormalizedCandle]:
        """Fetch REST candles for [start, end], confirm finalized bars, and record gaps."""
        if self._rest_client is None:
            raise ValueError("rest_client is required for REST backfill")

        state = self._get_or_create_stream(symbol, resolution)
        raw = await self._rest_client.get_historical_candles(
            symbol=symbol,
            resolution=resolution,
            start=start,
            end=end,
        )
        series = normalize_rest_candles(
            raw,
            symbol=symbol,
            resolution=resolution,
            as_of=as_of,
            expected_start=start,
            expected_end=end,
        )

        for candle in series.candles:
            if candle.is_complete:
                state.entries[candle.timestamp] = StreamCandleEntry(
                    candle=candle,
                    is_confirmed=True,
                    last_ws_update_us=None,
                )
                state.pending_confirmation.discard(candle.timestamp)
                state.missing_timestamps.discard(candle.timestamp)
            else:
                existing = state.entries.get(candle.timestamp)
                if self._should_preserve_provisional_ws(existing):
                    # Keep provisional WS OHLCV untouched and schedule re-confirmation
                    # once the interval closes rather than guessing freshness.
                    state.pending_confirmation.add(candle.timestamp)
                else:
                    state.entries[candle.timestamp] = StreamCandleEntry(
                        candle=candle,
                        is_confirmed=False,
                        last_ws_update_us=None,
                    )
                    state.pending_confirmation.add(candle.timestamp)

        for missing_dt in series.missing_timestamps:
            existing = state.entries.get(missing_dt)
            if existing is None or not existing.is_confirmed:
                state.missing_timestamps.add(missing_dt)

        self._scan_internal_confirmed_gaps(state)
        state.trim()
        return series.completed_candles

    @staticmethod
    def _scan_internal_confirmed_gaps(state: _StreamState) -> list[datetime]:
        """Detect any unrecorded missing intervals between confirmed candles in buffer."""
        confirmed_keys = sorted(
            k
            for k, entry in state.entries.items()
            if entry.is_confirmed and entry.candle.is_complete
        )
        added_gaps: list[datetime] = []
        if len(confirmed_keys) < 2:
            return added_gaps
        interval_delta = timedelta(seconds=RESOLUTION_SECONDS[state.resolution])
        for prev_dt, curr_dt in zip(confirmed_keys, confirmed_keys[1:]):
            gap_dt = prev_dt + interval_delta
            while gap_dt < curr_dt:
                existing = state.entries.get(gap_dt)
                if existing is None or not existing.is_confirmed:
                    if gap_dt not in state.missing_timestamps:
                        state.missing_timestamps.add(gap_dt)
                        added_gaps.append(gap_dt)
                gap_dt += interval_delta
        return added_gaps

    async def _backfill_and_confirm_rate_limited(
        self,
        *,
        symbol: str,
        resolution: SupportedResolution,
        start: int,
        end: int,
        as_of: datetime,
        max_rate_limit_retries: int = 2,
    ) -> list[NormalizedCandle]:
        attempt = 0
        while True:
            try:
                return await self.backfill_and_confirm(
                    symbol=symbol,
                    resolution=resolution,
                    start=start,
                    end=end,
                    as_of=as_of,
                )
            except DeltaRateLimitError as exc:
                if attempt >= max_rate_limit_retries:
                    raise
                delay = min(
                    5.0,
                    max(0.1, ((exc.retry_after_ms or 500) / 1000.0) * (attempt + 1)),
                )
                logger.warning(
                    "Rate limited during %s %s backfill; waiting %.2fs (attempt %d/%d)",
                    symbol,
                    resolution,
                    delay,
                    attempt + 1,
                    max_rate_limit_retries,
                )
                await asyncio.sleep(delay)
                attempt += 1

    async def backfill_after_reconnect(
        self,
        *,
        lookback_intervals: int = 5,
        min_warmup_bars: int | None = None,
        max_backfill_intervals: int = 200,
        max_candles_per_request: int = 1500,
        as_of: datetime | None = None,
    ) -> dict[tuple[str, SupportedResolution], list[NormalizedCandle]]:
        """Backfill tracked streams using aligned, contiguous, non-overlapping chunks."""
        if lookback_intervals <= 0:
            raise ValueError("lookback_intervals must be positive")
        if min_warmup_bars is not None and min_warmup_bars <= 0:
            raise ValueError("min_warmup_bars must be positive")
        if max_backfill_intervals < lookback_intervals:
            raise ValueError("max_backfill_intervals must be >= lookback_intervals")
        if not 1 <= max_candles_per_request <= 2000:
            raise ValueError("max_candles_per_request must be between 1 and 2000")

        now_utc = (
            datetime.now(timezone.utc)
            if as_of is None
            else (
                as_of.replace(tzinfo=timezone.utc)
                if as_of.tzinfo is None
                else as_of.astimezone(timezone.utc)
            )
        )
        now_s = int(now_utc.timestamp())
        confirmed_by_stream: dict[tuple[str, SupportedResolution], dict[datetime, NormalizedCandle]] = {}

        # Largest tracked interval per symbol: a higher-timeframe evaluation runs at the
        # close of the last completed HTF candle, which can be up to one HTF interval in
        # the past, and it needs ``min_warmup_bars`` lower-timeframe candles *before*
        # that close. Without the extra span a cold start rejected every 4h evaluation
        # ("Insufficient completed candles for 5m: 0 < 27") until the next 4h close.
        max_interval_by_symbol: dict[str, int] = {}
        for sym, res in self._streams:
            max_interval_by_symbol[sym] = max(max_interval_by_symbol.get(sym, 0), RESOLUTION_SECONDS[res])

        for symbol, resolution in list(self._streams):
            state = self._streams[(symbol, resolution)]
            interval_s = RESOLUTION_SECONDS[resolution]
            confirmed_existing = self.get_confirmed_candles(symbol, resolution)

            effective_lookback = lookback_intervals
            if min_warmup_bars is not None:
                htf_span_bars = -(-max_interval_by_symbol.get(symbol, interval_s) // interval_s)
                required_bars = min_warmup_bars + htf_span_bars
                if len(confirmed_existing) < required_bars:
                    # Add +2 intervals so the currently forming bucket + boundary rounding
                    # never leave completed candles 1-2 bars short of the requirement.
                    warmup_lookback = min(max_backfill_intervals, required_bars + 2)
                    effective_lookback = max(effective_lookback, warmup_lookback)

            lookback_start_s = now_s - (interval_s * effective_lookback)
            earliest_allowed_s = now_s - (interval_s * max_backfill_intervals)

            aligned_end_s = (now_s // interval_s) * interval_s
            candidate_starts = [lookback_start_s]
            unresolved = state.pending_confirmation | state.missing_timestamps
            if unresolved:
                candidate_starts.append(int(min(unresolved).timestamp()))
            if confirmed_existing:
                latest_closed_s = int(confirmed_existing[-1].close_time.timestamp())
                if latest_closed_s < aligned_end_s:
                    # Recover any closed intervals elapsed since the last hydrated/confirmed bar.
                    candidate_starts.append(latest_closed_s)

            desired_start_s = min(candidate_starts)
            if desired_start_s < earliest_allowed_s:
                logger.warning(
                    "Unresolved gaps older than %d intervals for %s %s clamped to %s",
                    max_backfill_intervals,
                    symbol,
                    resolution,
                    datetime.fromtimestamp(earliest_allowed_s, tz=timezone.utc).isoformat(),
                )
                desired_start_s = earliest_allowed_s

            # Align both bounds to inclusive candle-open boundaries before chunking
            # so unaligned wall-clock times never skip buckets between chunks.
            aligned_start_s = (desired_start_s // interval_s) * interval_s

            chunk_start_s = aligned_start_s
            while chunk_start_s <= aligned_end_s:
                chunk_end_s = min(
                    aligned_end_s,
                    chunk_start_s + (max_candles_per_request - 1) * interval_s,
                )
                confirmed = await self._backfill_and_confirm_rate_limited(
                    symbol=symbol,
                    resolution=resolution,
                    start=chunk_start_s,
                    end=chunk_end_s,
                    as_of=now_utc,
                )
                bucket = confirmed_by_stream.setdefault((symbol, resolution), {})
                for item in confirmed:
                    bucket[item.timestamp] = item
                chunk_start_s = chunk_end_s + interval_s

            # If joining hydrated DB candles with newly backfilled bars revealed an older
            # internal gap inside max_backfill_intervals, backfill that gap immediately too.
            remaining_gaps = [
                ts
                for ts in sorted(state.missing_timestamps)
                if int(ts.timestamp()) >= (earliest_allowed_s // interval_s) * interval_s
                and int(ts.timestamp()) + interval_s <= now_s
                and int(ts.timestamp()) < aligned_start_s
            ]
            if remaining_gaps:
                gap_start_s = int(remaining_gaps[0].timestamp())
                gap_end_s = int(remaining_gaps[-1].timestamp())
                while gap_start_s <= gap_end_s:
                    gap_chunk_end_s = min(
                        gap_end_s,
                        gap_start_s + (max_candles_per_request - 1) * interval_s,
                    )
                    confirmed = await self._backfill_and_confirm_rate_limited(
                        symbol=symbol,
                        resolution=resolution,
                        start=gap_start_s,
                        end=gap_chunk_end_s,
                        as_of=now_utc,
                    )
                    bucket = confirmed_by_stream.setdefault((symbol, resolution), {})
                    for item in confirmed:
                        bucket[item.timestamp] = item
                    gap_start_s = gap_chunk_end_s + interval_s

        return {
            key: [bucket[ts] for ts in sorted(bucket)]
            for key, bucket in confirmed_by_stream.items()
            if bucket
        }

    def hydrate_confirmed_candles(
        self,
        symbol: str,
        resolution: SupportedResolution,
        candles: list[NormalizedCandle],
    ) -> int:
        """Populate bounded buffer on startup with previously persisted confirmed candles.

        Never overwrites existing live entries and strictly ignores incomplete or future bars.
        """
        state = self._get_or_create_stream(symbol, resolution)
        added = 0
        for candle in sorted(candles, key=lambda c: c.timestamp):
            if not candle.is_complete or candle.is_future:
                continue
            if candle.timestamp in state.entries:
                continue
            state.entries[candle.timestamp] = StreamCandleEntry(
                candle=candle,
                is_confirmed=True,
                last_ws_update_us=None,
            )
            state.pending_confirmation.discard(candle.timestamp)
            state.missing_timestamps.discard(candle.timestamp)
            added += 1

        self._scan_internal_confirmed_gaps(state)
        state.trim()
        return added

    def ensure_streams(
        self,
        symbols: list[str],
        resolutions: list[SupportedResolution],
    ) -> None:
        """Register (symbol, resolution) streams before initial backfill or WS ticks arrive."""
        for symbol in symbols:
            for resolution in resolutions:
                self._get_or_create_stream(symbol, resolution)

    def get_confirmed_candles(
        self, symbol: str, resolution: SupportedResolution
    ) -> list[NormalizedCandle]:
        """Return confirmed finalized candles in oldest-first order."""
        state = self._streams.get((symbol, resolution))
        if state is None:
            return []
        return [
            state.entries[k].candle
            for k in sorted(state.entries)
            if state.entries[k].is_confirmed and state.entries[k].candle.is_complete
        ]

    def get_provisional_candles(
        self, symbol: str, resolution: SupportedResolution
    ) -> list[NormalizedCandle]:
        """Return unconfirmed provisional candles in oldest-first order."""
        state = self._streams.get((symbol, resolution))
        if state is None:
            return []
        return [
            state.entries[k].candle
            for k in sorted(state.entries)
            if not state.entries[k].is_confirmed
        ]

    def get_missing_timestamps(
        self, symbol: str, resolution: SupportedResolution
    ) -> list[datetime]:
        """Return unconfirmed missing interval timestamps in chronological order."""
        state = self._streams.get((symbol, resolution))
        if state is None:
            return []
        return sorted(state.missing_timestamps)

    def get_pending_confirmation(
        self, symbol: str, resolution: SupportedResolution
    ) -> list[datetime]:
        """Return candle timestamps rolled over on WS awaiting REST confirmation."""
        state = self._streams.get((symbol, resolution))
        if state is None:
            return []
        return sorted(state.pending_confirmation)

    def get_eviction_events(
        self, symbol: str, resolution: SupportedResolution
    ) -> list[EvictionEvent]:
        """Return recent bounded eviction events for data-quality observability."""
        state = self._streams.get((symbol, resolution))
        if state is None:
            return []
        return list(state.eviction_events)

    def get_stats(self, symbol: str, resolution: SupportedResolution) -> dict[str, int]:
        """Return stream counters for observability."""
        state = self._streams.get((symbol, resolution))
        if state is None:
            return {
                "buffered_candles": 0,
                "confirmed_candles": 0,
                "provisional_candles": 0,
                "missing_timestamps": 0,
                "pending_confirmation": 0,
                "duplicate_updates": 0,
                "out_of_order_updates": 0,
                "evicted_confirmed": 0,
                "evicted_unconfirmed": 0,
                "evicted_missing": 0,
            }
        confirmed = sum(1 for e in state.entries.values() if e.is_confirmed)
        return {
            "buffered_candles": len(state.entries),
            "confirmed_candles": confirmed,
            "provisional_candles": len(state.entries) - confirmed,
            "missing_timestamps": len(state.missing_timestamps),
            "pending_confirmation": len(state.pending_confirmation),
            "duplicate_updates": state.duplicate_updates,
            "out_of_order_updates": state.out_of_order_updates,
            "evicted_confirmed": state.evicted_confirmed,
            "evicted_unconfirmed": state.evicted_unconfirmed,
            "evicted_missing": state.evicted_missing,
        }
