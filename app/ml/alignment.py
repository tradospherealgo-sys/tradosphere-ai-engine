"""Causal multi-timeframe as-of alignment (Task 26C §8).

Given a base feature frame at a low TF (e.g. 5m) and one or more
higher-TF feature frames (15m, 1h, 4h), produce a single frame indexed
by the base TF's ``available_at`` where each higher-TF column carries
the most recent higher-TF value whose own ``available_at`` is
``<=`` the base row's ``available_at``.

Guarantees
----------
* Strict ``<=`` inequality: a higher-TF bar that is still open at the
  base row's close is NOT used.
* No forward-fill across unbounded gaps: a configurable
  ``max_staleness_seconds`` per higher TF caps how old the value may
  be (default: 3 × higher TF).  Beyond that, the column becomes NaN
  rather than carrying a stale value forward.
* No column renaming beyond a per-TF suffix, so column identity stays
  traceable.
"""

from __future__ import annotations

from typing import Mapping

import pandas as pd


def _as_of_merge(
    base: pd.DataFrame,
    higher: pd.DataFrame,
    *,
    tf_label: str,
    max_staleness_seconds: int,
) -> pd.DataFrame:
    """Merge a single higher-TF frame onto *base* using available_at."""
    base = base.sort_values("available_at").reset_index(drop=True)
    higher = higher.sort_values("available_at").reset_index(drop=True)

    # Drop the metadata columns from the higher frame before suffixing.
    higher_cols = [
        c for c in higher.columns if c not in ("event_time", "available_at", "close_time")
    ]
    renamed = higher[["available_at", *higher_cols]].rename(
        columns={c: f"{c}__{tf_label}" for c in higher_cols}
    )
    renamed = renamed.rename(columns={"available_at": f"available_at__{tf_label}"})

    merged = pd.merge_asof(
        base,
        renamed,
        left_on="available_at",
        right_on=f"available_at__{tf_label}",
        direction="backward",
        allow_exact_matches=True,
    )

    # Enforce staleness cap and null out downstream columns if exceeded.
    staleness = merged["available_at"] - merged[f"available_at__{tf_label}"]
    stale_mask = staleness > max_staleness_seconds
    for c in [f"{col}__{tf_label}" for col in higher_cols]:
        merged.loc[stale_mask, c] = float("nan")
    return merged


def align_mtf(
    base: pd.DataFrame,
    *,
    higher: Mapping[str, pd.DataFrame],
    higher_tf_seconds: Mapping[str, int],
    staleness_multiplier: int = 3,
) -> pd.DataFrame:
    """Return *base* with higher-TF columns attached, suffixed by TF label.

    Parameters
    ----------
    base : features frame at the LOW TF (must carry ``available_at``).
    higher : mapping of ``tf_label`` → features frame at that higher TF.
    higher_tf_seconds : mapping of ``tf_label`` → the TF's step in seconds.
    staleness_multiplier : how many higher-TF steps a value may persist
        before being nulled out.  Default 3.
    """
    out = base.sort_values("available_at").reset_index(drop=True)
    for tf_label, higher_df in higher.items():
        step = higher_tf_seconds[tf_label]
        out = _as_of_merge(
            out,
            higher_df,
            tf_label=tf_label,
            max_staleness_seconds=step * staleness_multiplier,
        )
    return out
