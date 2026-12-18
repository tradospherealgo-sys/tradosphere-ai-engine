import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Check, CheckCheck } from "lucide-react";
import { apiClient } from "@/api/client";
import {
  useAlertsQuery,
  useDatabaseHealthQuery,
  useMarketDataHealthQuery,
  useRiskEventsQuery,
} from "@/api/hooks";
import { formatUtcTimestamp } from "@/lib/utils";
import { PageContainer } from "@/components/layout/PageContainer";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Select } from "@/components/ui/select";
import { EmptyState, ErrorState, LoadingState } from "@/components/ui/state-panel";

export default function AlertsPage() {
  const queryClient = useQueryClient();
  const [statusFilter, setStatusFilter] = useState<
    "ALL" | "ACTIVE" | "ACKNOWLEDGED" | "RESOLVED"
  >("ALL");
  const [categoryFilter, setCategoryFilter] = useState<string>("ALL");
  const marketHealth = useMarketDataHealthQuery();
  const dbHealth = useDatabaseHealthQuery();
  const alertsQuery = useAlertsQuery(
    statusFilter === "ALL" ? undefined : statusFilter,
    categoryFilter === "ALL" ? undefined : categoryFilter,
  );
  const riskEventsQuery = useRiskEventsQuery(undefined, 25, 0);

  const ackMutation = useMutation({
    mutationFn: (id: string) => apiClient.acknowledgeAlert(id),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["alerts"] });
    },
  });

  const resolveMutation = useMutation({
    mutationFn: (id: string) => apiClient.resolveAlert(id),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["alerts"] });
    },
  });

  const integrityStreams =
    marketHealth.data?.candle_integrity.streams.filter(
      (s) => s.pending_confirmation.length > 0 || s.missing_timestamps.length > 0,
    ) ?? [];

  const persistedAlerts = alertsQuery.data?.items ?? [];

  return (
    <PageContainer
      title="Operational Alerts"
      description="Deduplicated persistent alerts for signals, risk events, worker failures, WebSocket disconnects, and candle integrity."
      actions={
        <div className="flex flex-wrap items-center gap-2">
          <Select
            aria-label="Alert Category Filter"
            value={categoryFilter}
            onChange={(e) => setCategoryFilter(e.target.value)}
            className="h-8 w-auto text-xs"
          >
            <option value="ALL">All Categories</option>
            <option value="SIGNAL">SIGNAL</option>
            <option value="RISK">RISK</option>
            <option value="DATA_QUALITY">DATA_QUALITY</option>
            <option value="WORKER">WORKER</option>
            <option value="WEBSOCKET">WEBSOCKET</option>
            <option value="DATABASE">DATABASE</option>
            <option value="PAPER">PAPER</option>
            <option value="SYSTEM">SYSTEM</option>
          </Select>
          <Select
            aria-label="Alert Status Filter"
            value={statusFilter}
            onChange={(e) =>
              setStatusFilter(
                e.target.value as "ALL" | "ACTIVE" | "ACKNOWLEDGED" | "RESOLVED",
              )
            }
            className="h-8 w-auto text-xs"
          >
            <option value="ALL">All Statuses</option>
            <option value="ACTIVE">Active</option>
            <option value="ACKNOWLEDGED">Acknowledged</option>
            <option value="RESOLVED">Resolved</option>
          </Select>
        </div>
      }
    >
      <Card>
        <CardHeader>
          <CardTitle>Persisted Alert Feed ({alertsQuery.data?.total ?? 0})</CardTitle>
          <CardDescription>
            Deduplicated by alert key with occurrence counters and resolution tracking.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          {alertsQuery.isLoading ? (
            <LoadingState label="Loading system alerts..." />
          ) : alertsQuery.isError ? (
            <ErrorState
              error={alertsQuery.error}
              onRetry={() => void alertsQuery.refetch()}
            />
          ) : persistedAlerts.length === 0 ? (
            <EmptyState
              title="No persisted alerts matching filter"
              badgeLabel="Clear"
              description="Signal notifications, risk rejections, worker restarts, and DB/WS faults appear here."
            />
          ) : (
            <div className="space-y-2">
              {persistedAlerts.map((alert) => (
                <div
                  key={alert.id}
                  className="flex flex-wrap items-center justify-between gap-3 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-4 py-3 text-xs"
                >
                  <div className="space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge
                        variant={
                          alert.severity === "ERROR" || alert.severity === "CRITICAL"
                            ? "bearish"
                            : alert.severity === "WARNING"
                              ? "warning"
                              : "info"
                        }
                      >
                        {alert.severity}
                      </Badge>
                      <Badge variant="neutral">{alert.category}</Badge>
                      <span className="font-semibold text-[var(--text-primary)]">
                        {alert.title}
                      </span>
                      <span className="font-mono text-[10px] text-[var(--text-muted)]">
                        ×{alert.occurrence_count} · {formatUtcTimestamp(alert.last_seen_at)}
                      </span>
                    </div>
                    <p className="text-[var(--text-secondary)]">{alert.message}</p>
                  </div>
                  <div className="flex items-center gap-2">
                    <Badge
                      variant={
                        alert.status === "RESOLVED"
                          ? "bullish"
                          : alert.status === "ACKNOWLEDGED"
                            ? "neutral"
                            : "warning"
                      }
                    >
                      {alert.status}
                    </Badge>
                    {alert.status === "ACTIVE" ? (
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={ackMutation.isPending || resolveMutation.isPending}
                        onClick={() => ackMutation.mutate(alert.id)}
                      >
                        <Check className="mr-1 h-3 w-3" />
                        {ackMutation.isPending ? "Acking..." : "Ack"}
                      </Button>
                    ) : null}
                    {alert.status !== "RESOLVED" ? (
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={ackMutation.isPending || resolveMutation.isPending}
                        onClick={() => resolveMutation.mutate(alert.id)}
                      >
                        <CheckCheck className="mr-1 h-3 w-3" />
                        {resolveMutation.isPending ? "Resolving..." : "Resolve"}
                      </Button>
                    ) : null}
                  </div>
                </div>
              ))}
            </div>
          )}
          {ackMutation.isError ? (
            <ErrorState error={ackMutation.error} title="Alert Acknowledge Failed" />
          ) : null}
          {resolveMutation.isError ? (
            <ErrorState error={resolveMutation.error} title="Alert Resolution Failed" />
          ) : null}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Candle Integrity & Feed Alerts</CardTitle>
          <CardDescription>
            Reflects real backend telemetry only — no fabricated price triggers or notifications.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          {marketHealth.isLoading ? (
            <LoadingState label="Inspecting backend operational alerts..." />
          ) : marketHealth.isError ? (
            <ErrorState
              error={marketHealth.error}
              onRetry={() => void marketHealth.refetch()}
            />
          ) : integrityStreams.length === 0 &&
            !(dbHealth.data?.enabled && !dbHealth.data.connected) ? (
            <EmptyState
              title="All monitored feeds clear"
              badgeLabel="Zero active integrity alerts"
              description="No missing candle intervals, pending backfill errors, or persistence failures reported."
            />
          ) : (
            <div className="space-y-2.5">
              {dbHealth.data?.enabled && !dbHealth.data.connected ? (
                <div className="flex items-center justify-between rounded-[var(--radius-md)] border border-[var(--market-bearish-border)] bg-[var(--market-bearish-soft)] px-4 py-3 text-xs">
                  <span>PostgreSQL persistence is currently unreachable.</span>
                  <Badge variant="bearish">DB Unavailable</Badge>
                </div>
              ) : null}
              {integrityStreams.map((stream) => (
                <div
                  key={`${stream.symbol}-${stream.resolution}`}
                  className="flex flex-wrap items-center justify-between gap-2 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-4 py-3 text-xs"
                >
                  <span className="font-mono font-semibold">
                    {stream.symbol} ({stream.resolution})
                  </span>
                  <span className="text-[var(--text-secondary)]">
                    Pending confirmation: {stream.pending_confirmation.length} ·
                    Missing intervals: {stream.missing_timestamps.length}
                  </span>
                </div>
              ))}
            </div>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Risk Gate Audit Events ({riskEventsQuery.data?.total ?? 0})</CardTitle>
          <CardDescription>
            Recent deterministic risk checks, approvals, lockouts, and rejections from /risk/events.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-2">
          {riskEventsQuery.isLoading ? (
            <LoadingState label="Loading risk audit log..." />
          ) : riskEventsQuery.isError ? (
            <ErrorState
              error={riskEventsQuery.error}
              onRetry={() => void riskEventsQuery.refetch()}
            />
          ) : (riskEventsQuery.data?.items?.length ?? 0) === 0 ? (
            <EmptyState
              title="No risk audit events recorded"
              description="Risk approvals, position limit checks, and daily loss lockouts appear here."
            />
          ) : (
            <div className="space-y-1.5">
              {(riskEventsQuery.data?.items ?? []).slice(0, 15).map((ev) => (
                <div
                  key={ev.id}
                  className="flex flex-wrap items-center justify-between gap-2 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-3 py-2 text-xs"
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <Badge variant={ev.approved ? "bullish" : "bearish"}>
                      {ev.approved ? "APPROVED" : "REJECTED"}
                    </Badge>
                    <span className="font-mono font-semibold">{ev.symbol}</span>
                    <span className="font-mono text-[11px] text-[var(--text-muted)]">
                      {ev.event_type}
                    </span>
                    <span className="text-[var(--text-secondary)]">{ev.reason}</span>
                  </div>
                  <span className="font-mono text-[10px] text-[var(--text-muted)]">
                    {formatUtcTimestamp(ev.created_at)}
                  </span>
                </div>
              ))}
            </div>
          )}
        </CardContent>
      </Card>
    </PageContainer>
  );
}
