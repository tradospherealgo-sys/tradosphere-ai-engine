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

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const DEFAULT_MD_HEALTH = {
  api_liveness: { status: "healthy" },
  exchange_connectivity: {
    status: "connected",
    rest_discovery_ok: true,
    last_discovery_at: "2026-06-01T12:00:00Z",
    last_error: null,
    discovered_total_products: 10,
    eligible_perpetual_count: 3,
    subscribed_symbols: ["BTCUSD", "ETHUSD", "XRPUSD"],
  },
  websocket_transport: {
    status: "connected",
    is_connected: true,
    reconnect_count: 0,
    last_pong_at: "2026-06-01T12:00:00Z",
    last_error: null,
  },
  per_symbol_feed_health: [],
  candle_integrity: {
    pending_confirmations_count: 0,
    missing_intervals_count: 0,
    streams: [],
    last_backfill_at: null,
    last_backfill_ok: true,
  },
  daily_data: {
    status: "ready",
    last_refresh_at: "2026-06-01T12:00:00Z",
    last_error: null,
    symbols_ready: ["BTCUSD"],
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
};

describe("AI Intelligence & Options Analytics workspaces", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("renders grounded AI report, separation notice, and RAG document indexing", async () => {
    const user = userEvent.setup();
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/health/market-data")) return jsonResponse(DEFAULT_MD_HEALTH);
      if (url.includes("/health/database")) {
        return jsonResponse({ enabled: false, connected: false, status: "disabled" });
      }
      if (url.endsWith("/health")) return jsonResponse({ status: "healthy" });

      if (url.includes("/ai/status")) {
        return jsonResponse({
          ai_enabled: true,
          ai_provider: "openai_compatible",
          ai_model: "gpt-4o-mini",
          api_key_configured: true,
          options_max_quote_age_seconds: 120,
          options_max_spread_pct: 0.25,
          options_min_oi_contracts: 10,
        });
      }
      if (url.includes("/ai/reports")) {
        return jsonResponse({ items: [], total: 0, limit: 10, offset: 0 });
      }
      if (url.includes("/rag/documents") && (!init?.method || init.method === "GET")) {
        return jsonResponse({ items: [], total: 0, limit: 50, offset: 0 });
      }
      if (url.includes("/rag/documents") && init?.method === "POST") {
        return jsonResponse({
          document_id: "doc-1",
          source_key: "notes/sweep",
          title: "Sweep Note",
          doc_type: "trading_note",
          version: 1,
          content_hash: "abc",
          chunk_count: 1,
          status: "created",
          created_at: "2026-06-01T12:00:00Z",
        });
      }
      if (url.includes("/ai/analyze")) {
        return jsonResponse({
          report_id: "rpt-1",
          symbol: "BTCUSD",
          trigger_timeframe: "15m",
          generated_at: "2026-06-01T12:05:00Z",
          analysis_mode: "ai_assisted",
          provider: "openai_compatible",
          model: "gpt-4o-mini",
          is_reliable: true,
          reliability_warnings: [],
          deterministic_verdict: "NO_TRADE",
          facts: [
            {
              label: "15m Latest Confirmed Candle",
              value: "count=40, close=50100, missing=0",
              source: "CandleStreamManager (confirmed)",
              timestamp: "2026-06-01T12:00:00Z",
            },
          ],
          calculations: {
            direction: "NO_TRADE",
            trigger_timeframe: "15m",
            is_underlying_only: true,
            entry_zone_low: null,
            entry_zone_high: null,
            stop_loss: null,
            planned_risk_reward: null,
            target_labels_and_prices: [],
            ema_alignment: "mixed",
            matched_levels: ["Daily S1"],
            liquidity_sweeps_count: 0,
            rejection_reasons: ["No confirmed sweep within lookback window"],
            daily_pivots_summary: null,
          },
          retrieved_sources: [
            {
              document_id: "doc-1",
              source_key: "notes/sweep",
              title: "Sweep Note",
              version: 1,
              doc_type: "trading_note",
              chunk_index: 0,
              excerpt: "Wait for clean reclaim before entry.",
              score: 1.42,
            },
          ],
          ai_commentary: {
            summary: "Deterministic engine sees mixed EMAs and withheld entry.",
            bull_case_notes: ["Holding Daily S1"],
            bear_case_notes: ["Mixed momentum"],
            risk_considerations: ["No sweep trigger yet"],
            uncertainty_statement: "Await clear 15m reclaim.",
          },
          ai_provider_error: null,
          token_usage: { total_tokens: 180 },
          safety_notice: "Deterministic strategy rules cannot be overridden by AI.",
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    render(
      <MemoryRouter initialEntries={["/ai-intelligence"]}>
        <AppProviders queryClient={createTestQueryClient()}>
          <AppRoutes />
        </AppProviders>
      </MemoryRouter>,
    );

    await waitFor(
      () => {
        expect(
          screen.getByText(/openai_compatible \(gpt-4o-mini\)/i),
        ).toBeInTheDocument();
      },
      { timeout: 4000 },
    );

    await user.click(screen.getByRole("button", { name: /analyze setup/i }));

    await waitFor(() => {
      expect(screen.getByText(/Verdict: NO_TRADE/i)).toBeInTheDocument();
    });
    expect(screen.getByText(/Sweep Note \(v1\)/i)).toBeInTheDocument();
    expect(
      screen.getByText(/Deterministic engine sees mixed EMAs and withheld entry/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/count=40, close=50100/i)).toBeInTheDocument();
  });

  it("renders dynamic options chain with eligible & rejected contract diagnostics", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/health/market-data")) return jsonResponse(DEFAULT_MD_HEALTH);
      if (url.includes("/health/database")) {
        return jsonResponse({ enabled: false, connected: false, status: "disabled" });
      }
      if (url.endsWith("/health")) return jsonResponse({ status: "healthy" });

      if (url.includes("/options/underlyings")) {
        return jsonResponse({
          status: "available",
          error_message: null,
          underlyings: [
            {
              underlying_symbol: "BTC",
              contract_count: 2,
              expiries: ["2026-06-05T12:00:00Z"],
              spot_price: 50000,
            },
          ],
        });
      }
      if (url.includes("/options/chain")) {
        return jsonResponse({
          underlying_symbol: "BTC",
          generated_at: "2026-06-01T12:00:00Z",
          selected_expiry: "2026-06-05T12:00:00Z",
          available_expiries: ["2026-06-05T12:00:00Z"],
          spot_price: 50000,
          underlying_strategy_context: {
            instrument: "BTCUSD",
            market_type: "perpetual_futures",
            is_underlying_only: true,
            direction: "NO_TRADE",
            data_quality_valid: true,
            rejection_reasons: [],
          },
          isolation_notice:
            "Underlying technical setup analysis is strictly separate from option-contract viability.",
          eligible_count: 1,
          rejected_count: 1,
          data_source_status: "available",
          error_message: null,
          contracts: [
            {
              symbol: "C-BTC-51000-050626",
              product_id: 201,
              underlying_symbol: "BTC",
              option_type: "call",
              strike_price: 51000,
              settlement_time: "2026-06-05T12:00:00Z",
              time_to_expiry_hours: 96,
              contract_value: 0.001,
              tick_size: 0.5,
              spot_price: 50000,
              mark_price: 620,
              best_bid: 615,
              best_ask: 625,
              bid_size: 12,
              ask_size: 14,
              mid_price: 620,
              spread_abs: 10,
              spread_pct: 0.016,
              mark_iv: 0.65,
              mark_iv_status: "exchange_provided",
              model_derived_iv: 0.648,
              model_iv_status: "solved_from_mid",
              iv_source_used_for_greeks: "exchange_mark_iv",
              bid_iv: 0.64,
              ask_iv: 0.66,
              volume: 420,
              open_interest: 150,
              oi_contracts: 150,
              oi_value_usd: 75000,
              quote_timestamp: "2026-06-01T11:59:55Z",
              quote_age_seconds: 5,
              exchange_greeks: { delta: 0.44, gamma: 0.0001, theta: -65, vega: 14 },
              model_greeks: {
                theoretical_price: 621.4,
                delta: 0.442,
                gamma: 0.00011,
                theta_per_day: -64.2,
                vega_per_1pct: 14.1,
                rho_per_1pct: 1.0,
                spot_used: 50000,
                iv_used: 0.65,
                risk_free_rate: 0.0,
                time_to_expiry_years: 0.011,
                calculation_status: "computed",
                missing_inputs: [],
                model_name: "black_scholes_european",
              },
              is_tradable: true,
              oi_reduce_only_mode: false,
              eligibility_status: "eligible",
              rejection_reasons: [],
              selection_notes: ["OTM call (spot 50000.00 vs strike 51000.00, Δ=0.442)"],
              risk_notes: [],
            },
            {
              symbol: "P-BTC-45000-050626",
              product_id: 202,
              underlying_symbol: "BTC",
              option_type: "put",
              strike_price: 45000,
              settlement_time: "2026-06-05T12:00:00Z",
              time_to_expiry_hours: 96,
              contract_value: 0.001,
              tick_size: 0.5,
              spot_price: 50000,
              mark_price: 120,
              best_bid: 80,
              best_ask: 160,
              bid_size: 1,
              ask_size: 2,
              mid_price: 120,
              spread_abs: 80,
              spread_pct: 0.666,
              mark_iv: null,
              mark_iv_status: "missing",
              model_derived_iv: 0.712,
              model_iv_status: "solved_from_mid",
              iv_source_used_for_greeks: "unavailable",
              bid_iv: null,
              ask_iv: null,
              volume: 2,
              open_interest: 1,
              oi_contracts: 1,
              oi_value_usd: 500,
              quote_timestamp: "2026-06-01T11:50:00Z",
              quote_age_seconds: 600,
              exchange_greeks: null,
              model_greeks: {
                theoretical_price: null,
                delta: null,
                gamma: null,
                theta_per_day: null,
                vega_per_1pct: null,
                rho_per_1pct: null,
                spot_used: null,
                iv_used: null,
                risk_free_rate: 0.0,
                time_to_expiry_years: 0.011,
                calculation_status: "insufficient_inputs",
                missing_inputs: ["implied_volatility"],
                model_name: "black_scholes_european",
              },
              is_tradable: true,
              oi_reduce_only_mode: false,
              eligibility_status: "rejected",
              rejection_reasons: [
                "Quote data is stale (600.0s > 120s max)",
                "Insufficient open interest (1.0 contracts < 10.0 minimum)",
              ],
              selection_notes: [],
              risk_notes: [],
            },
          ],
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    render(
      <MemoryRouter initialEntries={["/options"]}>
        <AppProviders queryClient={createTestQueryClient()}>
          <AppRoutes />
        </AppProviders>
      </MemoryRouter>,
    );

    await waitFor(
      () => {
        expect(screen.getAllByText("C-BTC-51000-050626").length).toBeGreaterThan(0);
      },
      { timeout: 4000 },
    );
    expect(screen.getByText("P-BTC-45000-050626")).toBeInTheDocument();
    expect(screen.getByText(/Underlying Only — Not an Option Signal/i)).toBeInTheDocument();
    expect(screen.getByText(/Eligible: 1/i)).toBeInTheDocument();
    expect(screen.getByText(/Rejected: 1/i)).toBeInTheDocument();
    expect(screen.getByText(/Greeks: Exchange Mark IV/i)).toBeInTheDocument();
    expect(screen.getByText(/Model Mid IV \(Unconfirmed\)/i)).toBeInTheDocument();

    // Select rejected contract with missing exchange mark_iv and verify it withholds Greeks IV
    await userEvent.setup().click(screen.getByText("P-BTC-45000-050626"));
    await waitFor(() => {
      expect(screen.getByText(/Greeks IV Unavailable/i)).toBeInTheDocument();
    });
    expect(screen.getByText(/71\.20%/i)).toBeInTheDocument();
  });
});
