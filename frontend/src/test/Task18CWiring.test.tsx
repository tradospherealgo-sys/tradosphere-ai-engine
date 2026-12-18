import { QueryClient } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AppProviders, AppRoutes } from "@/App";

function renderRoute(route: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <MemoryRouter initialEntries={[route]}>
      <AppProviders queryClient={qc}>
        <AppRoutes />
      </AppProviders>
    </MemoryRouter>,
  );
}

vi.mock("lightweight-charts", () => {
  const mkSeries = () => ({
    setData: vi.fn(),
    update: vi.fn(),
    applyOptions: vi.fn(),
    createPriceLine: vi.fn(() => ({})),
    removePriceLine: vi.fn(),
  });
  return {
    ColorType: { Solid: "solid" },
    CrosshairMode: { Normal: 0 },
    CandlestickSeries: "CandlestickSeries",
    HistogramSeries: "HistogramSeries",
    LineSeries: "LineSeries",
    createSeriesMarkers: vi.fn(() => ({ setMarkers: vi.fn(), detach: vi.fn() })),
    createChart: vi.fn(() => ({
      addSeries: vi.fn(() => mkSeries()),
      priceScale: vi.fn(() => ({ applyOptions: vi.fn() })),
      timeScale: vi.fn(() => ({ fitContent: vi.fn() })),
      subscribeCrosshairMove: vi.fn(),
      unsubscribeCrosshairMove: vi.fn(),
      applyOptions: vi.fn(),
      remove: vi.fn(),
    })),
  };
});

function okJson(payload: unknown) {
  return Promise.resolve(
    new Response(JSON.stringify(payload), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("Task 18C — Complete Frontend-Backend Wiring & Controls", () => {
  it("wires paper orders, fills, closed positions, history candles, and manual order flow on /terminal", async () => {
    const user = userEvent.setup();
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/health/database")) {
        return okJson({ enabled: true, connected: true, status: "connected", dialect: "postgresql" });
      }
      if (url.includes("/health/market-data")) {
        return okJson({
          api_liveness: { status: "healthy" },
          exchange_connectivity: {
            status: "connected",
            rest_discovery_ok: true,
            subscribed_symbols: ["BTCUSD", "ETHUSD", "XRPUSD"],
            subscribed_resolutions: ["5m", "15m", "1h", "4h"],
          },
          websocket_transport: { status: "connected", reconnect_count: 0, subscribed_channels: 12 },
          feed_statuses: [],
          candle_integrity: { total_pending_confirmation: 0, total_missing_intervals: 0, streams: [] },
          daily_data: { status: "ready", symbols_ready: ["BTCUSD"] },
          persistence: { enabled: true, connected: true, status: "connected", successful_writes: 1, failed_writes: 0 },
          workers: {},
        });
      }
      if (url.includes("/market-data/chart-analysis")) {
        return okJson({
          symbol: "BTCUSD",
          resolution: "15m",
          evaluation_time: "2026-12-17T10:00:00Z",
          confirmed_candles: [
            {
              timestamp: "2026-12-17T09:45:00Z",
              close_time: "2026-12-17T10:00:00Z",
              open: 50000,
              high: 50200,
              low: 49900,
              close: 50150,
              volume: 100,
              is_complete: true,
            },
          ],
          provisional_candles: [],
          ema9: [],
          ema_ready: false,
          ema_reason: "Warmup",
          swings: [],
          sweeps: [],
          pending_confirmation: [],
          missing_timestamps: [],
        });
      }
      if (url.includes("/market-data/history")) {
        return okJson({
          total: 1,
          limit: 50,
          offset: 0,
          items: [
            {
              id: "hist-1",
              symbol: "BTCUSD",
              resolution: "15m",
              open_time: "2026-12-17T09:30:00Z",
              close_time: "2026-12-17T09:45:00Z",
              open: "49900",
              high: "50100",
              low: "49850",
              close: "50000",
              volume: "50",
              is_complete: true,
              is_future: false,
              source: "delta_rest",
            },
          ],
        });
      }
      if (url.includes("/market-data/daily-pivots")) {
        return okJson({ available: false, reason: "n/a", candles: [], pivots: null });
      }
      if (url.includes("/paper/account")) {
        return okJson({
          id: "acc-1",
          account_key: "default",
          starting_balance: "10000",
          cash_balance: "9999",
          equity: "10005",
          realized_pnl: "-1",
          unrealized_pnl: "5",
          total_fees_paid: "1",
          total_slippage_paid: "0",
          daily_realized_pnl: "-1",
          daily_utc_date: "2026-12-17",
          open_positions_count: 1,
          is_trading_paused: false,
          updated_at: "2026-12-17T10:00:00Z",
        });
      }
      if (url.includes("/paper/positions") && url.includes("CLOSED")) {
        return okJson({ total: 0, limit: 50, offset: 0, items: [] });
      }
      if (url.includes("/paper/positions")) {
        return okJson({ total: 0, limit: 50, offset: 0, items: [] });
      }
      if (url.includes("/paper/orders") && init?.method === "POST") {
        return okJson({
          executed: true,
          idempotent_replay: false,
          message: "Executed paper LONG 2 BTCUSD @ 50000",
          risk_decision: { approved: true, rejection_reasons: [] },
          order: null,
          position: null,
          fills: [],
        });
      }
      if (url.includes("/paper/orders")) {
        return okJson({
          total: 1,
          limit: 50,
          offset: 0,
          items: [
            {
              id: "ord-1",
              idempotency_key: "k1",
              position_id: "pos-1",
              evaluation_id: null,
              symbol: "BTCUSD",
              side: "LONG",
              order_type: "SIMULATED_ENTRY",
              role: "ENTRY",
              requested_quantity: "2",
              filled_quantity: "2",
              limit_price: "50000",
              avg_fill_price: "50000",
              stop_loss: "49500",
              status: "FILLED",
              rejection_reason: null,
              created_at: "2026-12-17T10:00:00Z",
            },
          ],
        });
      }
      if (url.includes("/paper/fills")) {
        return okJson({
          total: 1,
          limit: 50,
          offset: 0,
          items: [
            {
              id: "fill-1",
              order_id: "ord-1",
              position_id: "pos-1",
              fill_role: "ENTRY",
              side: "BUY",
              base_price: "50000",
              fill_price: "50000",
              quantity: "2",
              fee_amount: "0.05",
              slippage_amount: "0.0",
              realized_pnl: "0",
              reason: "PAPER_ENTRY",
              fill_timestamp: "2026-12-17T10:00:00Z",
            },
          ],
        });
      }
      if (url.includes("/monitoring/status")) {
        return okJson({
          enabled: true,
          is_running: true,
          auto_execute_paper: true,
          evaluations_total: 4,
          accepted_signals_total: 1,
          rejected_signals_total: 3,
          duplicate_evals_skipped: 0,
          paper_executions_total: 1,
          paper_rejections_total: 0,
          tracked_streams: {},
        });
      }
      return okJson({});
    });
    vi.stubGlobal("fetch", fetchMock);

    renderRoute("/terminal");

    await waitFor(() => expect(screen.getByText(/Orders \(1\)/i)).toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: /Orders \(1\)/i }));
    // "FILLED" is also an order-status filter button; assert on the row's status badge.
    await waitFor(() =>
      expect(
        screen.getAllByText("FILLED").some((el) => el.closest("button") === null),
      ).toBe(true),
    );

    await user.click(screen.getByRole("button", { name: /Fills \(1\)/i }));
    await waitFor(() => expect(screen.getByText("0.05")).toBeInTheDocument());

    await user.click(screen.getByRole("button", { name: /^DB History/i }));
    await waitFor(() => expect(screen.getByText("delta_rest")).toBeInTheDocument());

    await user.type(screen.getByLabelText(/Entry Price/i), "50000");
    await user.type(screen.getByLabelText(/Stop Loss/i), "49500");
    await user.type(screen.getByLabelText(/Target \(TP1\)/i), "51000");
    await user.click(screen.getByRole("button", { name: /Simulate Paper Order/i }));
    await waitFor(() =>
      expect(screen.getByText(/Executed paper LONG 2 BTCUSD @ 50000/i)).toBeInTheDocument(),
    );
  });

  it("wires Risk Gate Audit Log on /alerts and server-side execution_mode + pagination on /journal", async () => {
    const user = userEvent.setup();
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = typeof input === "string" ? input : input.toString();
        calls.push(url);
        if (url.includes("/health/database")) {
          return okJson({ enabled: true, connected: true, status: "connected", dialect: "postgresql" });
        }
        if (url.includes("/health/market-data")) {
          return okJson({
            api_liveness: { status: "healthy" },
            exchange_connectivity: { status: "connected", subscribed_symbols: ["BTCUSD"] },
            websocket_transport: { status: "connected", reconnect_count: 0 },
            feed_statuses: [],
            candle_integrity: { total_pending_confirmation: 0, total_missing_intervals: 0, streams: [] },
            daily_data: { status: "ready" },
            persistence: { enabled: true, connected: true, status: "connected" },
            workers: {},
          });
        }
        if (url.includes("/alerts")) {
          return okJson({ total: 0, limit: 50, offset: 0, items: [] });
        }
        if (url.includes("/risk/events")) {
          return okJson({
            total: 1,
            limit: 25,
            offset: 0,
            items: [
              {
                id: "re-1",
                event_type: "RISK_REJECTED",
                severity: "WARNING",
                symbol: "BTCUSD",
                evaluation_id: null,
                approved: false,
                reason: "Daily loss lockout active",
                details: null,
                created_at: "2026-12-17T10:00:00Z",
              },
            ],
          });
        }
        if (url.includes("/journal/entries")) {
          return okJson({ total: 30, limit: 25, offset: 0, items: [] });
        }
        return okJson({});
      }),
    );

    renderRoute("/alerts");
    await waitFor(() => expect(screen.getByText(/Risk Gate Audit Events \(1\)/i)).toBeInTheDocument());
    expect(screen.getByText(/Daily loss lockout active/i)).toBeInTheDocument();

    cleanup();
    renderRoute("/journal");
    await waitFor(() => expect(screen.getByLabelText(/Execution Mode Filter/i)).toBeInTheDocument());
    await user.selectOptions(screen.getByLabelText(/Execution Mode Filter/i), "paper");
    await waitFor(() =>
      expect(calls.some((u) => u.includes("/journal/entries") && u.includes("execution_mode=paper"))).toBe(
        true,
      ),
    );
  });
});
