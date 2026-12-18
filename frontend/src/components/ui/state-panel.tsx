import type { ReactNode } from "react";
import { AlertTriangle, Database, Inbox, RefreshCw, WifiOff } from "lucide-react";
import { ApiError } from "@/api/client";
import { cn } from "@/lib/utils";
import { Button } from "./button";

export function Skeleton({ className }: { className?: string }) {
  return (
    <div
      aria-hidden="true"
      className={cn(
        "animate-pulse rounded-[var(--radius-sm)] bg-[var(--bg-surface-subtle)]",
        className,
      )}
    />
  );
}

export function SkeletonCard() {
  return (
    <div
      className="rounded-[var(--radius-lg)] border border-[var(--border-default)] bg-[var(--bg-surface)] p-4 sm:p-5"
      aria-busy="true"
      aria-label="Loading panel"
    >
      <Skeleton className="h-3 w-28" />
      <Skeleton className="mt-3 h-6 w-36" />
      <Skeleton className="mt-3 h-3 w-44" />
    </div>
  );
}

export function SkeletonTable({ rows = 4 }: { rows?: number }) {
  return (
    <div className="space-y-2.5 py-2" aria-busy="true" aria-label="Loading table">
      <Skeleton className="h-8 w-full" />
      {Array.from({ length: rows }).map((_, idx) => (
        <Skeleton key={idx} className="h-9 w-full" />
      ))}
    </div>
  );
}

export function LoadingState({
  label = "Loading data from Tradosphere API...",
}: {
  label?: string;
}) {
  return (
    <div
      className="flex flex-col items-center justify-center gap-2 rounded-[var(--radius-md)] border border-dashed border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-4 py-8 text-center"
      role="status"
    >
      <RefreshCw className="h-4 w-4 animate-spin text-[var(--text-muted)]" />
      <p className="text-xs font-medium text-[var(--text-secondary)]">{label}</p>
    </div>
  );
}

export function EmptyState({
  title,
  description,
  badgeLabel = "No live data fabricated",
  action,
}: {
  title: string;
  description: string;
  badgeLabel?: string;
  action?: ReactNode;
}) {
  return (
    <div className="flex flex-col items-center justify-center gap-2 rounded-[var(--radius-md)] border border-dashed border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-4 py-8 text-center">
      <Inbox className="h-5 w-5 text-[var(--text-muted)]" />
      <p className="text-xs font-semibold text-[var(--text-primary)]">{title}</p>
      <p className="max-w-md text-xs text-[var(--text-secondary)]">
        {description}
      </p>
      <span className="mt-1 rounded-[var(--radius-sm)] border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-0.5 text-[11px] font-medium text-[var(--text-muted)]">
        {badgeLabel}
      </span>
      {action ? <div className="mt-2">{action}</div> : null}
    </div>
  );
}

export function ErrorState({
  error,
  title,
  onRetry,
}: {
  error: unknown;
  title?: string;
  onRetry?: () => void;
}) {
  const apiError = error instanceof ApiError ? error : null;
  const isDisconnected = apiError?.isDisconnected ?? false;
  const isServiceUnavailable = apiError?.isServiceUnavailable ?? false;
  const detail =
    apiError?.detail ??
    (error instanceof Error ? error.message : "Unexpected request error");

  return (
    <div
      className="flex flex-col items-center justify-center gap-2 rounded-[var(--radius-md)] border border-[var(--market-bearish-border)] bg-[var(--market-bearish-soft)] px-4 py-7 text-center"
      role="alert"
    >
      {isDisconnected ? (
        <WifiOff className="h-5 w-5 text-[var(--market-bearish)]" />
      ) : isServiceUnavailable ? (
        <Database className="h-5 w-5 text-[var(--status-warning)]" />
      ) : (
        <AlertTriangle className="h-5 w-5 text-[var(--market-bearish)]" />
      )}
      <p className="text-xs font-semibold text-[var(--text-primary)]">
        {title ??
          (isDisconnected
            ? "Backend Service Disconnected"
            : isServiceUnavailable
              ? "Database / Service Temporarily Unavailable"
              : "Request Failed")}
      </p>
      <p className="max-w-md text-xs text-[var(--text-secondary)]">{detail}</p>
      {onRetry ? (
        <Button variant="outline" size="sm" onClick={onRetry} className="mt-1">
          Retry
        </Button>
      ) : null}
    </div>
  );
}

export function PersistenceUnavailableState({
  status,
  description,
}: {
  status: string;
  description: string;
}) {
  return (
    <div className="flex flex-col items-center justify-center gap-2 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-surface-subtle)] px-4 py-8 text-center">
      <Database className="h-5 w-5 text-[var(--status-warning)]" />
      <p className="text-xs font-semibold text-[var(--text-primary)]">
        Database Persistence: {status}
      </p>
      <p className="max-w-md text-xs text-[var(--text-secondary)]">
        {description}
      </p>
    </div>
  );
}
