import { QueryClient } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  DEFAULT_OVERLAY_CONFIG,
  buildCandlesAndVolume,
  buildEmaLineData,
  buildPriceLines,
  buildSwingAndSweepMarkers,
  formatChartTime,
  getChartPalette,
  isoToChartTime,
} from "@/lib/chartAdapters";
import type { ChartAnalysisResponse, NormalizedCandle } from "@/api/types";

const chartMockState = vi.hoisted(() => {
  const removePriceLine = vi.fn();
  const createPriceLine = vi.fn(() => ({ remove: vi.fn() }));
  const fitContent = vi.fn();
  const chartRemove = vi.fn();
  const applyOptions = vi.fn();
  const seriesSetData = vi.fn();
  const markersSet = vi.fn();
  const markersDetach = vi.fn();

  const createChartSpy = vi.fn(() => ({
    addSeries: vi.fn(() => ({
      setData: seriesSetData,
      applyOptions: vi.fn(),
      createPriceLine,
      removePriceLine,
    })),
    priceScale: vi.fn(() => ({ applyOptions: vi.fn() })),
    timeScale: vi.fn(() => ({ fitContent })),
    subscribeCrosshairMove: vi.fn(),
    applyOptions,
    remove: chartRemove,
  }));

  const createSeriesMarkersSpy = vi.fn(() => ({
    setMarkers: markersSet,
    detach: markersDetach,
  }));

  return {
    createChartSpy,
    createSeriesMarkersSpy,
    seriesSetData,
    markersSet,
    markersDetach,
    createPriceLine,
    removePriceLine,
    fitContent,
    chartRemove,
    applyOptions,
  };
});

vi.mock("lightweight-charts", async (importOriginal) => {
  const actual = await importOriginal<typeof import("lightweight-charts")>();
  return {
    ...actual,
    createChart: chartMockState.createChartSpy,
    createSeriesMarkers: chartMockState.createSeriesMarkersSpy,
  };
});

import { AppProviders, AppRoutes } from "@/App";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeCandle(ts: string, close: number, isComplete = true): NormalizedCandle {
  const startMs = Date.parse(ts);
  const closeIso = new Date(startMs + 900_000).toISOString();
  return {
    symbol: "BTCUSD",
    resolution: "15m",
    timestamp: ts,
    close_time: closeIso,
    open: close - 10,
    high: close + 20,
    low: close - 20,
    close,
    volume: 100,
    is_complete: isComplete,
    is_future: false,
  };
}

describe("Task 13 — Pure Chart Adapters & Integrity Guards", () => {
  const palette = getChartPalette("dark");

  it("orders candles ascending, preserves confirmed priority, and never bridges missing gaps", () => {
    const c1 = makeCandle("2026-12-16T09:00:00Z", 95000, true);
    const c3 = makeCandle("2026-12-16T09:30:00Z", 95200, true); // skips 09:15 gap!
    const provSameAsC1 = makeCandle("2026-12-16T09:00:00Z", 99999, false);
    const provNew = makeCandle("2026-12-16T09:45:00Z", 95300, false);

    // Out-of-order input sorted cleanly; no synthetic 09:15 bar injected
    const { candles, volume } = buildCandlesAndVolume(
      [c3, c1],
      [provSameAsC1, provNew],
      true,
      palette,
    );

    expect(candles).toHaveLength(3);
    expect(candles.map((c) => c.time)).toEqual([
      isoToChartTime("2026-12-16T09:00:00Z"),
      isoToChartTime("2026-12-16T09:30:00Z"),
      isoToChartTime("2026-12-16T09:45:00Z"),
    ]);
    // Confirmed c1 (95000) beats provisional c1 (99999)
    expect(candles[0].close).toBe(95000);
    // Provisional c4 keeps distinct wick color
    expect(candles[2].wickColor).toBe(palette.provisionalWick);
    expect(volume).toHaveLength(3);
    expect(formatChartTime(isoToChartTime("2026-12-16T09:00:00Z"), "utc")).toContain(
      "2026-12-16 09:00 UTC",
    );
  });

  it("suppresses EMA line during insufficient warm-up and builds verified swing/sweep/Fib overlays", () => {
    expect(
      buildEmaLineData(
        [{ timestamp: "2026-12-16T09:00:00Z", value: 95000 }],
        false,
      ),
    ).toEqual([]);
    expect(
      buildEmaLineData(
        [{ timestamp: "2026-12-16T09:00:00Z", value: 95000 }],
        true,
      ),
    ).toHaveLength(1);

    const markers = buildSwingAndSweepMarkers(
      [
        {
          kind: "low",
          price: 94000,
          timestamp: "2026-12-16T08:00:00Z",
          confirmed_at: "2026-12-16T09:00:00Z",
          bar_index: 5,
        },
      ],
      [
        {
          direction: "bullish",
          timeframe: "15m",
          swept_swing: {
            kind: "low",
            price: 94000,
            timestamp: "2026-12-16T08:00:00Z",
            confirmed_at: "2026-12-16T09:00:00Z",
            bar_index: 5,
          },
          sweep_candle_timestamp: "2026-12-16T09:15:00Z",
          sweep_candle_close_time: "2026-12-16T09:30:00Z",
          sweep_extreme_price: 93800,
          reclaim_close_price: 94200,
          penetration_pct: 0.0021,
        },
      ],
      true,
      true,
      palette,
    );
    expect(markers).toHaveLength(2);
    expect(markers[0].text).toBe("SL");
    expect(markers[1].text).toBe("Bull Sweep");

    const lines = buildPriceLines({
      pivots: {
        session_date: "2026-12-15",
        session_start: "2026-12-15T00:00:00Z",
        session_end: "2026-12-16T00:00:00Z",
        prev_high: 96000,
        prev_low: 92000,
        prev_close: 94500,
        pp: 94166.67,
        r1: 95694.67,
        r2: 96638.67,
        r3: 98166.67,
        s1: 92638.67,
        s2: 91694.67,
        s3: 90166.67,
      },
      swingRetracement: {
        direction: "bullish",
        anchor_low: {
          kind: "low",
          price: 94000,
          timestamp: "2026-12-16T08:00:00Z",
          confirmed_at: "2026-12-16T09:00:00Z",
          bar_index: 5,
        },
        anchor_high: {
          kind: "high",
          price: 96000,
          timestamp: "2026-12-16T08:45:00Z",
          confirmed_at: "2026-12-16T09:30:00Z",
          bar_index: 8,
        },
        levels: { "0.382": 95236, "0.618": 94764 },
      },
      setup: {
        id: "setup-1",
        symbol: "BTCUSD",
        trigger_timeframe: "15m",
        evaluation_time: "2026-12-16T09:30:00Z",
        direction: "LONG",
        is_underlying_only: true,
        entry_zone_low: 94000,
        entry_zone_high: 94200,
        stop_loss: 93700,
        planned_risk_reward: 2.0,
        targets: [{ label: "pivot_pp", price: 95000, risk_reward: 2.0 }],
        rejection_reasons: [],
      },
      config: DEFAULT_OVERLAY_CONFIG,
      palette,
    });
    // 7 pivots + 2 swing Fib + 2 entry + 1 stop + 1 target = 13 lines
    expect(lines).toHaveLength(13);
  });
});

describe("Task 13 — TradingTerminalPage Chart Lifecycle, Switching & Cleanup", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    if (typeof ResizeObserver === "undefined") {
      vi.stubGlobal(
        "ResizeObserver",
        class {
          observe = vi.fn();
          disconnect = vi.fn();
          unobserve = vi.fn();
        },
      );
    }
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("mounts chart, switches timeframe/instrument cleanly, handles insufficient history, and cleans up on unmount", async () => {
    const analysis15m: ChartAnalysisResponse = {
      symbol: "BTCUSD",
      resolution: "15m",
      evaluation_time: "2026-12-16T09:30:00Z",
      is_stale: false,
      is_quiet: false,
      confirmed_candles: [
        makeCandle("2026-12-16T09:00:00Z", 95000, true),
        makeCandle("2026-12-16T09:15:00Z", 95200, true),
      ],
      provisional_candles: [makeCandle("2026-12-16T09:30:00Z", 95300, false)],
      pending_confirmation: [],
      missing_timestamps: [],
      ema_period: 9,
      ema_warmup_required: 27,
      ema_ready: true,
      ema_reason: null,
      ema_points: [
        { timestamp: "2026-12-16T09:00:00Z", value: 94950 },
        { timestamp: "2026-12-16T09:15:00Z", value: 95050 },
      ],
      swings: [
        {
          kind: "low",
          price: 94980,
          timestamp: "2026-12-16T09:00:00Z",
          confirmed_at: "2026-12-16T09:30:00Z",
          bar_index: 0,
        },
      ],
      sweeps: [],
      swing_retracement: null,
      latest_setup: null,
    };

    const analysis5mEmpty: ChartAnalysisResponse = {
      ...analysis15m,
      resolution: "5m",
      confirmed_candles: [],
      provisional_candles: [],
      ema_ready: false,
      ema_reason: "Insufficient completed candles (0 / 27)",
      ema_points: [],
      swings: [],
    };

    vi.spyOn(window, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.endsWith("/health")) {
        return Promise.resolve(jsonResponse({ status: "healthy" }));
      }
      if (url.endsWith("/health/database")) {
        return Promise.resolve(
          jsonResponse({
            enabled: false,
            connected: false,
            status: "disabled",
            dialect: null,
            last_checked_at: null,
            last_error: null,
          }),
        );
      }
      if (url.endsWith("/health/market-data")) {
        return Promise.resolve(
          jsonResponse({
            api_liveness: { status: "healthy" },
            exchange_connectivity: {
              status: "connected",
              rest_discovery_ok: true,
              last_discovery_at: null,
              last_discovery_error: null,
              last_backfill_at: null,
              last_backfill_ok: true,
              last_backfill_error: null,
              discovered_total_products: 2,
              eligible_perpetual_count: 2,
              subscribed_symbols: ["BTCUSD", "XRPUSD"],
              subscribed_resolutions: ["5m", "15m"],
            },
            websocket_transport: {
              status: "connected",
              is_connected: true,
              is_running: true,
              reconnect_count: 0,
              desired_subscriptions: {},
              acknowledged_subscriptions: {},
              last_pong_at_monotonic: null,
              last_candle_at_monotonic: null,
              last_ack_at: null,
              last_error: null,
            },
            feed_statuses: [],
            candle_integrity: {
              total_pending_confirmation: 0,
              total_missing_intervals: 0,
              streams: [],
            },
            daily_data: {
              status: "missing",
              expected_completed_session_date: "2026-12-15",
              last_refresh_at: null,
              last_error: null,
              symbols_ready: [],
              missing_sessions: {},
            },
            persistence: {
              enabled: false,
              connected: false,
              status: "disabled",
              last_write_at: null,
              last_write_ok: null,
              last_error: null,
              successful_writes: 0,
              failed_writes: 0,
            },
          }),
        );
      }
      if (url.includes("/market-data/daily-pivots")) {
        return Promise.resolve(
          jsonResponse({
            symbol: "BTCUSD",
            status: "missing",
            reason: "Previous completed UTC daily session is unavailable",
            daily_candle: null,
            pivots: null,
          }),
        );
      }
      if (url.includes("/market-data/chart-analysis")) {
        if (url.includes("resolution=5m")) {
          return Promise.resolve(jsonResponse(analysis5mEmpty));
        }
        return Promise.resolve(jsonResponse(analysis15m));
      }
      return Promise.resolve(jsonResponse({}, 404));
    });

    const user = userEvent.setup();
    const view = render(
      <AppProviders
        queryClient={
          new QueryClient({
            defaultOptions: { queries: { retry: false, gcTime: 0 } },
          })
        }
      >
        <MemoryRouter initialEntries={["/terminal"]}>
          <AppRoutes />
        </MemoryRouter>
      </AppProviders>,
    );

    expect(
      await screen.findByTestId("lightweight-chart-container"),
    ).toBeInTheDocument();
    expect(chartMockState.createChartSpy).toHaveBeenCalledTimes(1);
    expect(chartMockState.fitContent).toHaveBeenCalledTimes(1);

    // Trigger Reset View and overlay toggle without reconstructing chart
    await user.click(screen.getByRole("button", { name: "Reset chart view" }));
    expect(chartMockState.fitContent).toHaveBeenCalledTimes(2);
    expect(chartMockState.createChartSpy).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: "EMA 9" }));
    expect(chartMockState.createChartSpy).toHaveBeenCalledTimes(1);

    // Switch to 5m with 0 candles -> explicit empty chart state shown
    await user.click(screen.getByRole("button", { name: "5M" }));
    await waitFor(() => {
      expect(
        screen.getByText(/No chart candles available for BTCUSD \(5M\)/i),
      ).toBeInTheDocument();
    });
    expect(chartMockState.chartRemove).toHaveBeenCalledTimes(1);

    // Switch back to 15m then unmount -> clean chart.remove() & marker detach
    await user.click(screen.getByRole("button", { name: "15M" }));
    expect(
      await screen.findByTestId("lightweight-chart-container"),
    ).toBeInTheDocument();

    view.unmount();
    expect(chartMockState.markersDetach).toHaveBeenCalled();
    expect(chartMockState.chartRemove).toHaveBeenCalledTimes(2);
  });
});
