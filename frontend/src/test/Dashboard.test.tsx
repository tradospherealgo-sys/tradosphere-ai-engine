import { QueryClient } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("lightweight-charts", async (importOriginal) => {
  const actual = await importOriginal<typeof import("lightweight-charts")>();
  return {
    ...actual,
    createChart: vi.fn(() => ({
      addSeries: vi.fn(() => ({
        setData: vi.fn(),
        applyOptions: vi.fn(),
        createPriceLine: vi.fn(() => ({})),
        removePriceLine: vi.fn(),
      })),
      priceScale: vi.fn(() => ({ applyOptions: vi.fn() })),
      timeScale: vi.fn(() => ({ fitContent: vi.fn() })),
      subscribeCrosshairMove: vi.fn(),
      applyOptions: vi.fn(),
      remove: vi.fn(),
    })),
    createSeriesMarkers: vi.fn(() => ({
      setMarkers: vi.fn(),
      detach: vi.fn(),
    })),
  };
});

import { AppProviders, AppRoutes } from "@/App";
import type { MarketDataCandlesResponse } from "@/api/types";
import { deriveMarketSnapshot, extractSignalEvidence } from "@/lib/marketDerived";

function createTestQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        gcTime: 0,
      },
    },
  });
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("Task 12 — Dashboard Data Derivation & Freshness", () => {
  it("keeps provisional candles distinct from confirmed prices and preserves null vs zero delta", () => {
    const base: MarketDataCandlesResponse = {
      symbol: "BTCUSD",
      resolution: "15m",
      confirmed_candles: [
        {
          symbol: "BTCUSD",
          resolution: "15m",
          timestamp: "2026-12-16T09:00:00Z",
          close_time: "2026-12-16T09:15:00Z",
          open: 95000,
          high: 95200,
          low: 94900,
          close: 95000,
          volume: 100,
          is_complete: true,
          is_future: false,
        },
      ],
      provisional_candles: [
        {
          symbol: "BTCUSD",
          resolution: "15m",
          timestamp: "2026-12-16T09:15:00Z",
          close_time: "2026-12-16T09:30:00Z",
          open: 95000,
          high: 96000,
          low: 94800,
          close: 95800,
          volume: 42,
          is_complete: false,
          is_future: false,
        },
      ],
      pending_confirmation: [],
      missing_timestamps: [],
    };

    const singleBar = deriveMarketSnapshot(base, undefined);
    expect(singleBar.latestConfirmed?.close).toBe(95000);
    expect(singleBar.latestProvisional?.close).toBe(95800);
    expect(singleBar.priceChangeAbs).toBeNull();

    // Two equal confirmed closes -> genuine zero delta (0), NOT null!
    const equalCloses = deriveMarketSnapshot(
      {
        ...base,
        confirmed_candles: [
          ...base.confirmed_candles,
          {
            ...base.confirmed_candles[0],
            timestamp: "2026-12-16T09:15:00Z",
            close_time: "2026-12-16T09:30:00Z",
          },
        ],
      },
      {
        symbol: "BTCUSD",
        resolution: "15m",
        subscribed_at_monotonic: 100,
        last_candle_at_monotonic: 110,
        is_quiet: false,
        is_stale: true,
        buffered_candles: 2,
        confirmed_candles: 2,
        provisional_candles: 0,
        duplicate_updates: 0,
        out_of_order_updates: 0,
        evicted_unconfirmed: 0,
        evicted_missing: 0,
      },
    );
    expect(equalCloses.priceChangeAbs).toBe(0);
    expect(equalCloses.freshness).toBe("stale");
    expect(equalCloses.warnings.some((w) => w.includes("stale"))).toBe(true);
  });

  it("extracts strategy evidence safely", () => {
    const parsed = extractSignalEvidence({
      id: "sig-1",
      symbol: "BTCUSD",
      strategy_name: "mtf_sweep",
      strategy_config_hash: "abc",
      trigger_timeframe: "15m",
      evaluation_time: "2026-12-16T09:15:00Z",
      direction: "LONG",
      is_underlying_only: true,
      entry_zone_low: "94800",
      entry_zone_high: "95100",
      stop_loss: "94400",
      planned_risk_reward: "2.5",
      targets: [],
      evidence: {
        condition: "bullish",
        matched_levels: ["pivot_s1"],
        bullish_factors: ["EMA 9 bullish across 4h, 1h, 15m, 5m"],
        bearish_factors: [],
        conflicts: [],
        ema_alignment: { alignment: "bullish", timeframes: { "15m": { bias: "bullish" } } },
      },
      rejection_reasons: [],
    });
    expect(parsed.condition).toBe("bullish");
    expect(parsed.emaAlignment).toBe("bullish");
    expect(parsed.matchedLevels).toEqual(["pivot_s1"]);
  });
});

describe("Task 12 — Data-Driven Overview & Live Market Workspace", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("renders confirmed market metrics, daily pivots, persisted intelligence, and instrument switches", async () => {
    vi.spyOn(window, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.endsWith("/health")) {
        return Promise.resolve(jsonResponse({ status: "healthy" }));
      }
      if (url.endsWith("/health/database")) {
        return Promise.resolve(
          jsonResponse({
            enabled: true,
            connected: true,
            status: "connected",
            dialect: "postgresql",
            last_checked_at: "2026-12-16T09:15:00Z",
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
              discovered_total_products: 10,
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
              last_pong_at_monotonic: 100,
              last_candle_at_monotonic: 100,
              last_ack_at: null,
              last_error: null,
            },
            feed_statuses: [
              {
                symbol: "BTCUSD",
                resolution: "15m",
                subscribed_at_monotonic: 1,
                last_candle_at_monotonic: 2,
                is_quiet: false,
                is_stale: false,
                buffered_candles: 2,
                confirmed_candles: 2,
                provisional_candles: 1,
                duplicate_updates: 0,
                out_of_order_updates: 0,
                evicted_unconfirmed: 0,
                evicted_missing: 0,
              },
              {
                symbol: "XRPUSD",
                resolution: "15m",
                subscribed_at_monotonic: 1,
                last_candle_at_monotonic: 2,
                is_quiet: false,
                is_stale: true,
                buffered_candles: 0,
                confirmed_candles: 0,
                provisional_candles: 0,
                duplicate_updates: 0,
                out_of_order_updates: 0,
                evicted_unconfirmed: 0,
                evicted_missing: 0,
              },
            ],
            candle_integrity: {
              total_pending_confirmation: 0,
              total_missing_intervals: 0,
              streams: [],
            },
            daily_data: {
              status: "ready",
              expected_completed_session_date: "2026-12-15",
              last_refresh_at: "2026-12-16T00:05:00Z",
              last_error: null,
              symbols_ready: ["BTCUSD"],
              missing_sessions: {},
            },
            persistence: {
              enabled: true,
              connected: true,
              status: "connected",
              last_write_at: null,
              last_write_ok: true,
              last_error: null,
              successful_writes: 10,
              failed_writes: 0,
            },
          }),
        );
      }
      if (url.includes("/market-data/candles")) {
        if (url.includes("symbol=XRPUSD")) {
          return Promise.resolve(
            jsonResponse({
              symbol: "XRPUSD",
              resolution: "15m",
              confirmed_candles: [],
              provisional_candles: [],
              pending_confirmation: ["2026-12-16T09:00:00Z"],
              missing_timestamps: [],
            }),
          );
        }
        return Promise.resolve(
          jsonResponse({
            symbol: "BTCUSD",
            resolution: "15m",
            confirmed_candles: [
              {
                symbol: "BTCUSD",
                resolution: "15m",
                timestamp: "2026-12-16T08:45:00Z",
                close_time: "2026-12-16T09:00:00Z",
                open: 94800,
                high: 95100,
                low: 94700,
                close: 95000,
                volume: 120,
                is_complete: true,
                is_future: false,
              },
              {
                symbol: "BTCUSD",
                resolution: "15m",
                timestamp: "2026-12-16T09:00:00Z",
                close_time: "2026-12-16T09:15:00Z",
                open: 95000,
                high: 95500,
                low: 94950,
                close: 95400,
                volume: 150,
                is_complete: true,
                is_future: false,
              },
            ],
            provisional_candles: [
              {
                symbol: "BTCUSD",
                resolution: "15m",
                timestamp: "2026-12-16T09:15:00Z",
                close_time: "2026-12-16T09:30:00Z",
                open: 95400,
                high: 95700,
                low: 95350,
                close: 95600,
                volume: 30,
                is_complete: false,
                is_future: false,
              },
            ],
            pending_confirmation: [],
            missing_timestamps: [],
          }),
        );
      }
      if (url.includes("/market-data/chart-analysis")) {
        if (url.includes("symbol=XRPUSD")) {
          return Promise.resolve(
            jsonResponse({
              symbol: "XRPUSD",
              resolution: "15m",
              evaluation_time: "2026-12-16T09:15:00Z",
              is_stale: true,
              is_quiet: false,
              confirmed_candles: [],
              provisional_candles: [],
              pending_confirmation: ["2026-12-16T09:00:00Z"],
              missing_timestamps: [],
              ema_period: 9,
              ema_warmup_required: 27,
              ema_ready: false,
              ema_reason: "Insufficient completed candles",
              ema_points: [],
              swings: [],
              sweeps: [],
              swing_retracement: null,
              latest_setup: null,
            }),
          );
        }
        return Promise.resolve(
          jsonResponse({
            symbol: "BTCUSD",
            resolution: "15m",
            evaluation_time: "2026-12-16T09:15:00Z",
            is_stale: false,
            is_quiet: false,
            confirmed_candles: [
              {
                symbol: "BTCUSD",
                resolution: "15m",
                timestamp: "2026-12-16T08:45:00Z",
                close_time: "2026-12-16T09:00:00Z",
                open: 94800,
                high: 95100,
                low: 94700,
                close: 95000,
                volume: 120,
                is_complete: true,
                is_future: false,
              },
              {
                symbol: "BTCUSD",
                resolution: "15m",
                timestamp: "2026-12-16T09:00:00Z",
                close_time: "2026-12-16T09:15:00Z",
                open: 95000,
                high: 95500,
                low: 94950,
                close: 95400,
                volume: 150,
                is_complete: true,
                is_future: false,
              },
            ],
            provisional_candles: [
              {
                symbol: "BTCUSD",
                resolution: "15m",
                timestamp: "2026-12-16T09:15:00Z",
                close_time: "2026-12-16T09:30:00Z",
                open: 95400,
                high: 95700,
                low: 95350,
                close: 95600,
                volume: 30,
                is_complete: false,
                is_future: false,
              },
            ],
            pending_confirmation: [],
            missing_timestamps: [],
            ema_period: 9,
            ema_warmup_required: 27,
            ema_ready: false,
            ema_reason: "Insufficient completed candles",
            ema_points: [],
            swings: [],
            sweeps: [],
            swing_retracement: null,
            latest_setup: null,
          }),
        );
      }
      if (url.includes("/market-data/daily-pivots")) {
        if (url.includes("symbol=XRPUSD")) {
          return Promise.resolve(
            jsonResponse({
              symbol: "XRPUSD",
              status: "missing",
              reason: "Previous completed UTC daily session 2026-12-15 is missing",
              daily_candle: null,
              pivots: null,
            }),
          );
        }
        return Promise.resolve(
          jsonResponse({
            symbol: "BTCUSD",
            status: "available",
            reason: null,
            daily_candle: {
              symbol: "BTCUSD",
              timestamp: "2026-12-15T00:00:00Z",
              close_time: "2026-12-16T00:00:00Z",
              open: 94000,
              high: 96000,
              low: 92000,
              close: 94500,
              volume: 5000,
              is_complete: true,
              is_future: false,
            },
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
          }),
        );
      }
      if (url.includes("/strategy/signals")) {
        return Promise.resolve(
          jsonResponse({
            total: 2,
            limit: 20,
            offset: 0,
            items: [
              {
                id: "sig-long",
                symbol: "BTCUSD",
                strategy_name: "tradosphere_mtf_liquidity_sweep",
                strategy_config_hash: "h1",
                trigger_timeframe: "15m",
                evaluation_time: "2026-12-16T09:15:00Z",
                direction: "LONG",
                is_underlying_only: true,
                entry_zone_low: "94800",
                entry_zone_high: "95100",
                stop_loss: "94400",
                planned_risk_reward: "2.40",
                targets: [],
                evidence: {
                  condition: "bullish",
                  matched_levels: ["pivot_s1"],
                  bullish_factors: ["EMA 9 bullish across 4h, 1h, 15m, 5m"],
                  bearish_factors: [],
                  conflicts: [],
                  ema_alignment: { alignment: "bullish" },
                },
                rejection_reasons: [],
              },
              {
                id: "sig-no-trade",
                symbol: "BTCUSD",
                strategy_name: "tradosphere_mtf_liquidity_sweep",
                strategy_config_hash: "h1",
                trigger_timeframe: "15m",
                evaluation_time: "2026-12-16T09:00:00Z",
                direction: "NO_TRADE",
                is_underlying_only: true,
                entry_zone_low: null,
                entry_zone_high: null,
                stop_loss: null,
                planned_risk_reward: null,
                targets: [],
                evidence: null,
                rejection_reasons: ["No confirmed liquidity sweep detected"],
              },
            ],
          }),
        );
      }
      if (url.includes("/journal/entries")) {
        return Promise.resolve(
          jsonResponse({ total: 0, limit: 10, offset: 0, items: [] }),
        );
      }
      if (url.includes("/backtests/runs")) {
        return Promise.resolve(
          jsonResponse({ total: 0, limit: 10, offset: 0, items: [] }),
        );
      }
      return Promise.resolve(jsonResponse({ detail: "Not found" }, 404));
    });

    const user = userEvent.setup();
    render(
      <AppProviders queryClient={createTestQueryClient()}>
        <MemoryRouter initialEntries={["/overview"]}>
          <AppRoutes />
        </MemoryRouter>
      </AppProviders>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("latest-confirmed-price")).toHaveTextContent(
        "95,400.00",
      );
    });
    expect(screen.getByTestId("overview-freshness-badge")).toHaveTextContent(
      "healthy",
    );
    expect(
      await screen.findByText(/Daily Fibonacci Overview \(BTCUSD\)/i),
    ).toBeInTheDocument();
    expect(await screen.findByText(/pivot_s1/i)).toBeInTheDocument();
    expect(
      screen.getByText(/Underlying Setup Only \(Not Options Advice\)/i),
    ).toBeInTheDocument();

    // Switch to NO_TRADE tab and inspect rejection reason
    await user.click(screen.getByRole("button", { name: "NO_TRADE" }));
    expect(
      await screen.findByText(/No confirmed liquidity sweep detected/i),
    ).toBeInTheDocument();

    // Switch instrument to XRPUSD -> stale feed & missing daily session explicitly shown!
    await user.selectOptions(
      screen.getByLabelText("Overview Instrument"),
      "XRPUSD",
    );
    await waitFor(() => {
      expect(screen.getByTestId("overview-freshness-badge")).toHaveTextContent(
        "stale",
      );
    });
    expect(await screen.findByText(/Daily Pivots: missing/i)).toBeInTheDocument();

    // Navigate to Trading Terminal Live Workspace & inspect Provisional WS tab
    await user.click(screen.getByRole("link", { name: "Trading Terminal" }));
    expect(
      await screen.findByRole("heading", { name: /Trading Terminal — XRPUSD/i }),
    ).toBeInTheDocument();

    await user.selectOptions(
      screen.getByLabelText("Chart Instrument"),
      "BTCUSD",
    );
    await user.click(
      await screen.findByRole("button", { name: /Provisional WS \(1\)/i }),
    );
    expect((await screen.findAllByText("Provisional")).length).toBeGreaterThanOrEqual(
      2,
    );
  });
});
