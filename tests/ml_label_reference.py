"""EXECUTABLE SPECIFICATION ORACLE for the Task 26E label policy.

This is NOT the 26F labeler and lives under tests/ on purpose: it is a small,
slow, obviously-correct reference that pins the audited policy so a future
production labeler can be differential-tested against it.  It trains nothing,
writes no datasets and is imported by no application code.

Policy (see docs/ml/26E_LABEL_DESIGN.md, section "26D/26E audit amendments"):

* Decision time = close of bar t.  Entry = OPEN of bar t+1 (never bar t).
* Two independent barrier simulations (LONG side, SHORT side) over bars
  t+1 .. t+H.  Each side ends as exactly one of
      TP | SL | SL_AMBIGUOUS | MH   (MH = max-hold / timeout at close of t+H)
* Within a bar the order of events is known ONLY from the bar's open:
    - open beyond a barrier  -> that barrier was touched first (gap-through).
    - open between barriers and BOTH extremes reached -> unknowable ->
      SL_AMBIGUOUS (counted as a stop-out).  No fill model is invented.
* Class (total function, no undefined cell):
      LONG    iff long==TP  and short!=TP
      SHORT   iff short==TP and long!=TP
      NEUTRAL otherwise  (neither TP, or the conflict case both TP)
* INVALID is a different thing from NEUTRAL: bad/NaN sigma, missing entry bar,
  any missing bar inside the horizon window, incomplete horizon at the end of
  the series, or a take-profit distance that does not clear costs.
* t1 (label availability) = max(close of long exit bar, close of short exit
  bar, close of entry bar).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np


@dataclass(frozen=True)
class Spec:
    horizon: int
    k_tp: float = 2.0
    k_sl: float = 1.0
    cost: float = 0.0012
    step: int = 300
    min_tp_cost_multiple: float = 1.0   # TP distance must exceed this * cost


@dataclass(frozen=True)
class Side:
    kind: str            # TP | SL | SL_AMBIGUOUS | MH
    offset: int          # 1..H (bar index relative to t)
    exit_price: float


@dataclass(frozen=True)
class Label:
    valid: bool
    reason: str                      # "" if valid, else INVALID_* code
    cls: Optional[int] = None        # +1 LONG, -1 SHORT, 0 NEUTRAL
    entry_price: float = float("nan")
    entry_time: int = -1
    t1: int = -1
    long: Optional[Side] = None
    short: Optional[Side] = None
    conflict_both_tp: bool = False
    net_return_long: float = float("nan")
    net_return_short: float = float("nan")


def _simulate(direction: int, o, h, l, c, entry: float, sigma: float, spec: Spec, t: int) -> Side:
    tp = entry * (1 + direction * spec.k_tp * sigma)
    sl = entry * (1 - direction * spec.k_sl * sigma)
    for off in range(1, spec.horizon + 1):
        b = t + off
        if direction == 1:
            tp_touch, sl_touch = h[b] >= tp, l[b] <= sl
            open_tp, open_sl = o[b] >= tp, o[b] <= sl
        else:
            tp_touch, sl_touch = l[b] <= tp, h[b] >= sl
            open_tp, open_sl = o[b] <= tp, o[b] >= sl
        if open_tp:                       # gap-through TP at the open: TP first
            return Side("TP", off, tp)    # credit the barrier only, never the better open
        if open_sl:                       # gap-through SL at the open: SL first
            return Side("SL", off, o[b])  # stop fills at the (worse) open
        if tp_touch and sl_touch:
            return Side("SL_AMBIGUOUS", off, sl)
        if sl_touch:
            return Side("SL", off, sl)
        if tp_touch:
            return Side("TP", off, tp)
    return Side("MH", spec.horizon, c[t + spec.horizon])


def label_row(time, o, h, l, c, sigma_series, t: int, spec: Spec) -> Label:
    n = len(c)
    sigma = sigma_series[t]
    if not np.isfinite(sigma) or sigma <= 0:
        return Label(False, "INVALID_SIGMA")
    if t + 1 >= n or time[t + 1] != time[t] + spec.step:
        return Label(False, "INVALID_ENTRY_BAR_MISSING" if t + 1 < n else "INVALID_PARTIAL_HORIZON")
    if t + spec.horizon >= n:
        return Label(False, "INVALID_PARTIAL_HORIZON")
    window = time[t: t + spec.horizon + 1]
    if not (np.diff(window) == spec.step).all():
        return Label(False, "INVALID_GAP_IN_HORIZON")
    if spec.k_tp * sigma <= spec.min_tp_cost_multiple * spec.cost:
        return Label(False, "INVALID_TP_BELOW_COST")
    entry = float(o[t + 1])
    L = _simulate(+1, o, h, l, c, entry, sigma, spec, t)
    S = _simulate(-1, o, h, l, c, entry, sigma, spec, t)
    both = L.kind == "TP" and S.kind == "TP"
    if L.kind == "TP" and S.kind != "TP":
        cls = 1
    elif S.kind == "TP" and L.kind != "TP":
        cls = -1
    else:
        cls = 0
    close_of = lambda off: int(time[t + off]) + spec.step
    t1 = max(close_of(1), close_of(L.offset), close_of(S.offset))
    return Label(
        True, "", cls, entry, int(time[t + 1]), t1, L, S, both,
        (L.exit_price - entry) / entry - spec.cost,
        (entry - S.exit_price) / entry - spec.cost,
    )


# ---------------------------------------------------------------------------
# Chronological walk-forward with purging + embargo
# ---------------------------------------------------------------------------


def walk_forward_folds(decision_time, t1, *, n_folds: int, min_train_frac: float,
                       test_frac: float, embargo_seconds: int = 0):
    """Expanding-window folds.  decision_time sorted ascending.

    train_i = { i : decision_time_i < test_start - embargo  AND  t1_i < test_start }
    (purge is conservative: t1 == test_start is purged).
    Raises if the fold geometry does not fit inside the series.
    """
    if min_train_frac + n_folds * test_frac > 1.0 + 1e-12:
        raise ValueError(
            f"infeasible: {min_train_frac}+{n_folds}*{test_frac} = "
            f"{min_train_frac + n_folds * test_frac:.2f} > 1"
        )
    dt = np.asarray(decision_time)
    t1 = np.asarray(t1)
    n = len(dt)
    folds = []
    for k in range(n_folds):
        a = int(round((min_train_frac + k * test_frac) * n))
        b = int(round((min_train_frac + (k + 1) * test_frac) * n))
        test = np.arange(a, b)
        ts = dt[a]
        train = np.where((dt < ts - embargo_seconds) & (t1 < ts))[0]
        folds.append((train, test))
    return folds
