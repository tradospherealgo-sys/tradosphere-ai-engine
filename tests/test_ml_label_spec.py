"""Task 26E independent-verification tests (executable policy spec)."""

from __future__ import annotations

import numpy as np
import pytest

from tests.ml_label_reference import Spec, label_row, walk_forward_folds

STEP = 300
SIG = 0.01    # sigma used in hand fixtures: TP=+2%, SL=-1% for the long side


def _bars(rows, t0=1_700_000_000):
    """rows: list of (o,h,l,c). Returns arrays + constant sigma series."""
    a = np.array(rows, float)
    n = len(a)
    time = t0 + np.arange(n) * STEP
    return time, a[:, 0], a[:, 1], a[:, 2], a[:, 3], np.full(n, SIG)


def _lab(rows, H=3, t=0, **kw):
    time, o, h, l, c, s = _bars(rows)
    return label_row(time, o, h, l, c, s, t, Spec(horizon=H, step=STEP, **kw))


FLAT = (100, 100.2, 99.8, 100)


# ---- entry timing / no same-candle look-ahead ----------------------------------------

def test_entry_is_next_bar_open_not_decision_bar_close():
    rows = [(100, 100, 100, 100), (103, 103, 102, 103), FLAT, FLAT, FLAT]  # t=0 close 100, next open 103
    lab = _lab(rows, H=3)
    assert lab.entry_price == 103 and lab.entry_time == 1_700_000_000 + STEP


def test_decision_bar_extremes_are_ignored():
    # bar t has a huge range that would hit any barrier; it must not matter.
    rows = [(100, 200, 1, 100), FLAT, FLAT, FLAT, FLAT]
    assert _lab(rows, H=3).cls == 0


# ---- class resolution -----------------------------------------------------------------

def test_long_tp_only():
    rows = [FLAT, (100, 102.5, 99.5, 102), FLAT, FLAT, FLAT]
    lab = _lab(rows)
    assert lab.cls == 1 and lab.long.kind == "TP" and lab.short.kind == "SL"


def test_short_tp_only():
    rows = [FLAT, (100, 100.5, 97.5, 98), FLAT, FLAT, FLAT]
    lab = _lab(rows)
    assert lab.cls == -1 and lab.short.kind == "TP" and lab.long.kind == "SL"


def test_timeout_is_valid_neutral_and_distinct_from_invalid():
    lab = _lab([FLAT] * 6)
    assert lab.valid and lab.cls == 0 and lab.long.kind == "MH" and lab.short.kind == "MH"
    assert not _lab([FLAT] * 3, H=3).valid   # partial horizon -> INVALID, never NEUTRAL


def test_both_sides_stopped_is_neutral():
    rows = [FLAT, (100, 101.5, 99.6, 101), (101, 101, 98.5, 99), FLAT, FLAT]  # +1.5% then -1.5%
    lab = _lab(rows, H=3)
    assert lab.cls == 0 and lab.long.kind == "SL" and lab.short.kind == "SL"


def test_long_tp_with_short_timeout_is_long():
    # only possible when SL is wider than the move; short never stops nor profits.
    rows = [FLAT, (100, 100.9, 99.9, 100.5), (100.5, 102.2, 100.4, 102), FLAT, FLAT]
    lab = _lab(rows, H=3, k_sl=1.0)
    # short SL is +1% = 101 -> touched at bar 1 (100.9<101: not touched), bar 2 high 102.2 -> SL
    assert lab.long.kind == "TP"
    assert lab.cls == 1


@pytest.mark.parametrize("seed", range(40))
def test_both_tp_is_impossible_when_ktp_greater_than_ksl(seed):
    rng = np.random.default_rng(seed)
    n = 40
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.012, n)))
    o = np.r_[close[0], close[:-1]]
    h = np.maximum(o, close) * (1 + np.abs(rng.normal(0, 0.006, n)))
    l = np.minimum(o, close) * (1 - np.abs(rng.normal(0, 0.006, n)))
    time = 1_700_000_000 + np.arange(n) * STEP
    s = np.full(n, 0.01)
    for t in range(0, n - 12):
        lab = label_row(time, o, h, l, close, s, t, Spec(horizon=10, step=STEP))
        assert lab.valid and not lab.conflict_both_tp


def test_both_tp_can_occur_when_ktp_below_ksl_and_is_neutral():
    # k_tp=0.5 < k_sl=2: a whipsaw tags both TPs before either SL.
    rows = [FLAT, (100, 100.6, 99.99, 100.5), (100.5, 100.6, 99.4, 99.5), FLAT, FLAT]
    lab = _lab(rows, H=3, k_tp=0.5, k_sl=2.0, min_tp_cost_multiple=0.0)
    assert lab.conflict_both_tp and lab.cls == 0


# ---- same-bar ambiguity / gaps / simultaneous touches --------------------------------

def test_same_bar_straddle_is_stop_for_both_sides_hence_neutral():
    rows = [FLAT, (100, 103, 98, 100), FLAT, FLAT, FLAT]   # open mid-range, spans +2% and -1%
    lab = _lab(rows)
    assert lab.long.kind == "SL_AMBIGUOUS" and lab.short.kind == "SL_AMBIGUOUS" and lab.cls == 0


def test_gap_through_tp_at_open_resolves_tp_first_even_if_bar_later_reverses():
    # entry bar 1 opens 100 (TP 102 / SL 99); bar 2 OPENS at 103 (above TP) then collapses to 90.
    rows = [FLAT, (100, 100.5, 99.5, 100), (103, 104, 90, 95), FLAT, FLAT]
    lab = _lab(rows)
    assert lab.long.kind == "TP" and lab.long.offset == 2
    assert lab.long.exit_price == pytest.approx(102.0)      # barrier credited, never the better open
    assert lab.short.kind == "SL" and lab.short.exit_price == 103   # short stop gapped at the open
    assert lab.cls == 1


def test_barriers_are_anchored_to_entry_open_so_entry_bar_cannot_gap_through_them():
    lab = _lab([FLAT, (200, 200, 200, 200), FLAT, FLAT, FLAT])
    assert lab.entry_price == 200
    assert lab.long.kind in ("SL", "MH", "TP")   # evaluated vs 204/198, not vs the prior close of 100
    assert lab.long.kind != "TP" or lab.long.offset > 1


def test_gap_through_stop_fills_at_open_not_barrier():
    # entry bar 1 opens 100; bar 2 opens at 97 (below long SL 99): SL first, fill at open 97
    rows = [FLAT, (100, 100.5, 99.9, 100), (97, 98, 96, 97), FLAT, FLAT]
    lab = _lab(rows)
    assert lab.long.kind == "SL" and lab.long.exit_price == 97
    assert lab.net_return_long == pytest.approx(97 / 100 - 1 - 0.0012)


def test_net_return_includes_round_trip_cost():
    lab = _lab([FLAT, (100, 102.5, 99.5, 102), FLAT, FLAT, FLAT])
    assert lab.net_return_long == pytest.approx(0.02 - 0.0012)
    assert lab.short.kind == "SL" and lab.short.exit_price == pytest.approx(101.0)
    assert lab.net_return_short == pytest.approx(-0.01 - 0.0012)


# ---- invalid vs neutral ---------------------------------------------------------------

@pytest.mark.parametrize("sigma,reason", [(np.nan, "INVALID_SIGMA"), (0.0, "INVALID_SIGMA"),
                                         (0.0004, "INVALID_TP_BELOW_COST")])
def test_invalid_sigma_and_cost_guard(sigma, reason):
    time, o, h, l, c, s = _bars([FLAT] * 6)
    s[0] = sigma
    lab = label_row(time, o, h, l, c, s, 0, Spec(horizon=3, step=STEP))
    assert not lab.valid and lab.reason == reason and lab.cls is None


def test_missing_candle_inside_horizon_is_invalid_not_skipped():
    time, o, h, l, c, s = _bars([FLAT] * 8)
    time = np.delete(time, 2); o, h, l, c, s = (np.delete(x, 2) for x in (o, h, l, c, s))
    lab = label_row(time, o, h, l, c, s, 0, Spec(horizon=4, step=STEP))
    assert not lab.valid and lab.reason == "INVALID_GAP_IN_HORIZON"


def test_missing_entry_bar_is_invalid():
    time, o, h, l, c, s = _bars([FLAT] * 8)
    time = np.delete(time, 1); o, h, l, c, s = (np.delete(x, 1) for x in (o, h, l, c, s))
    assert label_row(time, o, h, l, c, s, 0, Spec(horizon=3, step=STEP)).reason == "INVALID_ENTRY_BAR_MISSING"


def test_last_h_rows_are_invalid_partial_horizon():
    time, o, h, l, c, s = _bars([FLAT] * 20)
    H = 5
    reasons = [label_row(time, o, h, l, c, s, t, Spec(horizon=H, step=STEP)).valid for t in range(20)]
    assert reasons[: 20 - H] == [True] * (20 - H) and not any(reasons[20 - H:])


# ---- label availability / leakage -----------------------------------------------------

def test_t1_is_after_decision_time_and_covers_both_side_exits():
    rows = [FLAT, (100, 102.5, 99.5, 102), FLAT, FLAT, FLAT, FLAT]
    time, o, h, l, c, s = _bars(rows)
    lab = label_row(time, o, h, l, c, s, 0, Spec(horizon=4, step=STEP))
    decision = int(time[0]) + STEP
    assert lab.t1 > decision
    assert lab.t1 == int(time[1]) + STEP        # both sides resolve on bar 1 -> t1 = its close


def test_t1_waits_for_the_slower_side():
    # long TP on bar 1, but short never resolves until MH -> t1 must be the horizon close
    rows = [FLAT, (100, 102.5, 100, 102.4), (102.4, 102.6, 102.2, 102.5), FLAT, FLAT]
    time, o, h, l, c, s = _bars(rows)
    lab = label_row(time, o, h, l, c, s, 0, Spec(horizon=3, step=STEP))
    assert lab.short.kind == "SL"               # short stopped on bar 1 (high 102.5 > 101)
    lab2 = label_row(time, o, h, l, c, s, 0, Spec(horizon=3, step=STEP, k_sl=5.0))
    assert lab2.short.kind == "MH" and lab2.t1 == int(time[3]) + STEP


def test_future_bars_beyond_horizon_never_change_the_label():
    rng = np.random.default_rng(0)
    n = 60
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    o = np.r_[close[0], close[:-1]]
    h = np.maximum(o, close) * 1.003
    l = np.minimum(o, close) * 0.997
    time = 1_700_000_000 + np.arange(n) * STEP
    s = np.full(n, 0.01)
    base = [label_row(time, o, h, l, close, s, t, Spec(horizon=8, step=STEP)) for t in range(20)]
    o2, h2, l2, c2 = o.copy(), h.copy(), l.copy(), close.copy()
    for a in (o2, h2, l2, c2):
        a[29:] *= 3.7                                    # only bars strictly after t+H for t<=20
    pert = [label_row(time, o2, h2, l2, c2, s, t, Spec(horizon=8, step=STEP)) for t in range(20)]
    assert base == pert


def test_label_calculation_is_reproducible():
    rng = np.random.default_rng(3)
    n = 200
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    o = np.r_[close[0], close[:-1]]
    h, l = np.maximum(o, close) * 1.004, np.minimum(o, close) * 0.996
    time = 1_700_000_000 + np.arange(n) * STEP
    s = np.full(n, 0.01)
    run = lambda: [label_row(time, o, h, l, close, s, t, Spec(horizon=12, step=STEP)) for t in range(n)]
    assert run() == run()


# ---- purging / embargo / chronological integrity --------------------------------------

def _series(n=1000, H=12):
    dec = 1_700_000_000 + (np.arange(n) + 1) * STEP        # decision = bar close
    t1 = dec + (H + 1) * STEP                              # worst-case: entry bar + full horizon
    return dec, t1


def test_folds_are_chronological_disjoint_and_expanding():
    dec, t1 = _series()
    folds = walk_forward_folds(dec, t1, n_folds=4, min_train_frac=0.6, test_frac=0.1)
    assert len(folds) == 4
    prev_end = -1
    prev_train = 0
    for train, test in folds:
        assert test[0] > prev_end and np.all(np.diff(test) == 1)
        prev_end = test[-1]
        assert train.max() < test.min()                     # no train sample after test start
        assert len(train) >= prev_train                     # expanding
        prev_train = len(train)


def test_purge_removes_every_train_sample_whose_label_reaches_the_test_window():
    dec, t1 = _series(H=12)
    for train, test in walk_forward_folds(dec, t1, n_folds=4, min_train_frac=0.6, test_frac=0.1):
        assert (t1[train] < dec[test[0]]).all()
        # and nothing that could be kept was dropped: the immediate predecessors beyond
        # the label span are still present
        cutoff = np.searchsorted(dec, dec[test[0]] - (12 + 1) * STEP, side="left")
        assert train.max() >= cutoff - 2


def test_purge_gap_equals_horizon_plus_entry_bar_so_embargo_of_H_is_redundant():
    dec, t1 = _series(H=12)
    f0 = walk_forward_folds(dec, t1, n_folds=4, min_train_frac=0.6, test_frac=0.1, embargo_seconds=0)
    f1 = walk_forward_folds(dec, t1, n_folds=4, min_train_frac=0.6, test_frac=0.1, embargo_seconds=12 * STEP)
    for (a, _), (b, _) in zip(f0, f1):
        assert np.array_equal(a, b)
    f2 = walk_forward_folds(dec, t1, n_folds=4, min_train_frac=0.6, test_frac=0.1, embargo_seconds=30 * STEP)
    assert len(f2[0][0]) < len(f0[0][0])                    # a LONGER embargo does bite


def test_equality_t1_equals_test_start_is_purged():
    dec = 1_700_000_000 + np.arange(100) * STEP
    t1 = dec.copy() + 1                                      # tiny label span
    t1[59] = dec[60]                                         # label resolves exactly at test start
    (train, test), *_ = walk_forward_folds(dec, t1, n_folds=4, min_train_frac=0.6, test_frac=0.1)
    assert test[0] == 60 and 59 not in train


def test_design_doc_fold_geometry_5x10pct_after_60pct_is_infeasible():
    dec, t1 = _series()
    with pytest.raises(ValueError, match="infeasible"):
        walk_forward_folds(dec, t1, n_folds=5, min_train_frac=0.6, test_frac=0.1)


# ---- cost arithmetic: TP and SL distances are separate quantities --------------------

@pytest.mark.parametrize("tf,atr,tp_over_c,sl_over_c,breakeven", [
    ("5m", 0.00146, 2.43, 1.22, 0.607),
    ("15m", 0.00277, 4.62, 2.31, 0.478),
    ("1h", 0.00588, 9.80, 4.90, 0.401),
    ("4h", 0.01194, 19.90, 9.95, 0.367),
])
def test_cost_ratios_and_net_breakeven_hit_rate(tf, atr, tp_over_c, sl_over_c, breakeven):
    c, tp, sl = 0.0012, 2.0 * atr, 1.0 * atr
    assert tp / c == pytest.approx(tp_over_c, abs=0.02)
    assert sl / c == pytest.approx(sl_over_c, abs=0.02)
    # EV = p*(TP-c) - (1-p)*(SL+c) = 0  ->  p = (SL+c)/(TP+SL)
    assert (sl + c) / (tp + sl) == pytest.approx(breakeven, abs=0.002)
    assert 1 / 3 < breakeven        # the "33%" in the design doc is the GROSS break-even only
