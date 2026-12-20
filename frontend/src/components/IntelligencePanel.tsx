import { useIntelligenceReportQuery } from "@/api/hooks";
import type { IntelligenceReport, SupportedResolution } from "@/api/types";
import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { EmptyState, ErrorState, SkeletonCard } from "@/components/ui/state-panel";

const TIMEFRAMES: readonly SupportedResolution[] = ["5m", "15m", "1h", "4h"];

/** Pure view of a report: exported so the data flow can be tested without a network. */
export function IntelligenceReportView({ report: raw }: { report: IntelligenceReport }) {
  // Defensive: a malformed payload must degrade this panel, never crash the page.
  const report: IntelligenceReport = {
    ...raw,
    order_flow: raw.order_flow ?? {},
    bullish_evidence: raw.bullish_evidence ?? [],
    bearish_evidence: raw.bearish_evidence ?? [],
    no_trade_reasons: raw.no_trade_reasons ?? [],
    scores: raw.scores ?? { directional_score: 0, evidence_strength: 0, conflict_ratio: 0, methodology: "" },
  };
  const warmup = TIMEFRAMES.map((tf) => {
    const of = report.order_flow[tf];
    const insufficient = of?.notes?.find((n) => n.startsWith("insufficient_history"));
    return { tf, of, insufficient };
  });
  return (
    <div className="space-y-3 text-sm" data-testid="intelligence-report">
      <div className="flex flex-wrap items-center gap-2">
        <Badge variant={report.data_quality_ok ? "info" : "warning"}>
          {report.data_quality_ok ? "Data quality OK" : "Data quality failed"}
        </Badge>
        <Badge variant="neutral">Bias: {report.directional_bias}</Badge>
        <Badge variant="neutral">Regime: {report.regime}</Badge>
      </div>

      {report.no_trade_reasons.length > 0 && (
        <p data-testid="no-trade-reasons" className="text-[var(--text-secondary)]">
          No-trade reasons: {report.no_trade_reasons.join(", ")}
        </p>
      )}

      <div className="grid gap-2 sm:grid-cols-2">
        <div>
          <p className="font-medium">Bullish evidence ({report.bullish_evidence.length})</p>
          <ul className="list-disc pl-4 text-xs text-[var(--text-secondary)]">
            {report.bullish_evidence.slice(0, 8).map((e, i) => (
              <li key={`b${i}`}>{e}</li>
            ))}
          </ul>
        </div>
        <div>
          <p className="font-medium">Bearish evidence ({report.bearish_evidence.length})</p>
          <ul className="list-disc pl-4 text-xs text-[var(--text-secondary)]">
            {report.bearish_evidence.slice(0, 8).map((e, i) => (
              <li key={`s${i}`}>{e}</li>
            ))}
          </ul>
        </div>
      </div>

      <div>
        <p className="font-medium">Order flow by timeframe</p>
        <ul className="text-xs text-[var(--text-secondary)] tabular-nums">
          {warmup.map(({ tf, of, insufficient }) => (
            <li key={tf} data-testid={`of-${tf}`}>
              {tf}:{" "}
              {insufficient
                ? `warming up (${insufficient})`
                : of?.availability?.trade_prints
                  ? `buy ${of.buy_volume} / sell ${of.sell_volume}, ${of.aggressive_pressure}`
                  : "unavailable"}
            </li>
          ))}
        </ul>
      </div>

      <p className="text-xs text-[var(--text-muted)]">
        {report.scores.methodology} Read-only context; it does not place or modify orders.
      </p>
    </div>
  );
}

export function IntelligencePanel({
  symbol,
  resolution,
}: {
  symbol: string;
  resolution: SupportedResolution;
}) {
  const q = useIntelligenceReportQuery(symbol, resolution);
  return (
    <Card>
      <CardHeader>
        <CardTitle>Market Intelligence ({symbol})</CardTitle>
        <CardDescription>
          Fused structure, SMC, volume and live order flow. Advisory context only.
        </CardDescription>
      </CardHeader>
      <CardContent>
        {q.isLoading ? (
          <SkeletonCard />
        ) : q.isError ? (
          <ErrorState error={q.error} title="Intelligence report unavailable" onRetry={() => void q.refetch()} />
        ) : q.data ? (
          <IntelligenceReportView report={q.data} />
        ) : (
          <EmptyState title="No intelligence report" description="The backend returned no report." />
        )}
      </CardContent>
    </Card>
  );
}
