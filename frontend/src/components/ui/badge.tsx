import type { HTMLAttributes } from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const badgeVariants = cva(
  "inline-flex items-center gap-1.5 rounded-[var(--radius-sm)] border px-2 py-0.5 text-xs font-medium tabular-nums",
  {
    variants: {
      variant: {
        neutral:
          "border-[var(--border-default)] bg-[var(--bg-surface-subtle)] text-[var(--text-secondary)]",
        bullish:
          "border-[var(--market-bullish-border)] bg-[var(--market-bullish-soft)] text-[var(--market-bullish)]",
        bearish:
          "border-[var(--market-bearish-border)] bg-[var(--market-bearish-soft)] text-[var(--market-bearish)]",
        warning:
          "border-[var(--border-default)] bg-[var(--status-warning-soft)] text-[var(--status-warning)]",
        info: "border-[var(--border-default)] bg-[var(--status-info-soft)] text-[var(--status-info)]",
      },
    },
    defaultVariants: {
      variant: "neutral",
    },
  },
);

export interface BadgeProps
  extends HTMLAttributes<HTMLSpanElement>,
    VariantProps<typeof badgeVariants> {}

export function Badge({ className, variant, ...props }: BadgeProps) {
  return (
    <span className={cn(badgeVariants({ variant }), className)} {...props} />
  );
}
