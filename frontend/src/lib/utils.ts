import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]): string {
  return twMerge(clsx(inputs));
}

export type TimezoneDisplay = "utc" | "local";

export function formatUtcTimestamp(iso: string | null | undefined): string {
  if (!iso) {
    return "—";
  }
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  return `${date.toISOString().replace("T", " ").slice(0, 19)} UTC`;
}

export function formatDisplayTimestamp(
  iso: string | null | undefined,
  mode: TimezoneDisplay = "local",
): string {
  if (!iso) {
    return "—";
  }
  if (mode === "utc") {
    return formatUtcTimestamp(iso);
  }
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  return new Intl.DateTimeFormat(undefined, {
    year: "numeric",
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}

export function formatNumeric(
  value: number | string | null | undefined,
  decimals = 2,
): string {
  if (value === null || value === undefined || value === "") {
    return "—";
  }
  const num = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(num)) {
    return "—";
  }
  return num.toLocaleString(undefined, {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

export function formatPriceAdaptive(
  value: number | string | null | undefined,
): string {
  if (value === null || value === undefined || value === "") {
    return "—";
  }
  const num = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(num)) {
    return "—";
  }
  const absVal = Math.abs(num);
  const decimals = absVal >= 1000 ? 2 : absVal >= 10 ? 3 : 4;
  return formatNumeric(num, decimals);
}

export function formatWinRatePercent(
  value: number | string | null | undefined,
  decimals = 1,
): string {
  if (value === null || value === undefined || value === "") {
    return "—";
  }
  const num = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(num)) {
    return "—";
  }
  return `${(num * 100).toFixed(decimals)}%`;
}

export function formatDecimalMetric(
  value: number | string | null | undefined,
  decimals = 2,
): string {
  return formatNumeric(value, decimals);
}
