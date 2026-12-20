import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { IntelligenceReport } from "@/api/types";
import { IntelligencePanel } from "@/components/IntelligencePanel";

const REPORT: IntelligenceReport = {
  instrument: "BTCUSD",
  primary_timeframe: "15m",
  generated_at: "2026-12-20T10:00:00Z",
  regime: "bullish",
  directional_bias: "bullish",
  order_flow: {
    "5m": {
      timeframe: "5m",
      availability: { trade_prints: true, book_l2_snapshot: true },
      buy_volume: 50,
      sell_volume: 10,
      delta: 40,
      cvd: 40,
      book_imbalance: 0.1,
      aggressive_pressure: "buy",
      notes: ["window_seconds=300"],
    },
    "4h": {
      timeframe: "4h",
      availability: { trade_prints: false, book_l2_snapshot: true },
      buy_volume: null,
      sell_volume: null,
      delta: null,
      cvd: null,
      book_imbalance: 0.1,
      aggressive_pressure: "unknown",
      notes: ["window_seconds=14400", "insufficient_history[4h]:have=43s:need=14400s"],
    },
  },
  bullish_evidence: ["structure[4h]=bullish", "of_pressure[5m]=buy"],
  bearish_evidence: [],
  conflicting_evidence: [],
  per_timeframe_freshness_seconds: {},
  data_quality_ok: true,
  data_quality_issues: [],
  invalidation_conditions: [],
  no_trade_reasons: ["no_directional_bias"],
  scores: {
    directional_score: 1,
    evidence_strength: 0.2,
    conflict_ratio: 0,
    methodology: "NOT a calibrated probability.",
  },
};

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={qc}>
      <IntelligencePanel symbol="BTCUSD" resolution="15m" />
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Task 27A — IntelligencePanel data flow", () => {
  it("fetches /intelligence/report and renders evidence, warm-up and read-only disclosure", async () => {
    const fetchMock = vi.fn<typeof fetch>(
      async () =>
        new Response(JSON.stringify(REPORT), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
    );
    vi.stubGlobal("fetch", fetchMock);
    renderPanel();
    await waitFor(() => expect(screen.getByTestId("intelligence-report")).toBeTruthy());
    const url = String(fetchMock.mock.calls[0][0]);
    expect(url).toContain("/intelligence/report");
    expect(url).toContain("symbol=BTCUSD");
    expect(url).toContain("primary_timeframe=15m");
    expect(screen.getByText(/Bias: bullish/)).toBeTruthy();
    expect(screen.getByText(/structure\[4h\]=bullish/)).toBeTruthy();
    expect(screen.getByTestId("of-5m").textContent).toContain("buy 50 / sell 10");
    expect(screen.getByTestId("of-4h").textContent).toContain("warming up");
    expect(screen.getByTestId("of-1h").textContent).toContain("unavailable");
    expect(screen.getByTestId("no-trade-reasons").textContent).toContain("no_directional_bias");
    expect(screen.getByText(/does not place or modify orders/)).toBeTruthy();
    for (const call of fetchMock.mock.calls) {
      const init: RequestInit = call[1] ?? {};
      expect((init.method ?? "GET").toUpperCase()).toBe("GET");
    }
  });

  it("shows an error state (no fabricated data) when the backend fails", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(JSON.stringify({ detail: "market_data_service_unavailable" }), { status: 503 }),
      ),
    );
    renderPanel();
    await waitFor(() => expect(screen.getByText(/Intelligence report unavailable/)).toBeTruthy());
    expect(screen.queryByTestId("intelligence-report")).toBeNull();
  });
});
