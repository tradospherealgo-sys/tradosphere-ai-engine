"""Tradosphere ML feature-engineering package.

Task 26C — causal historical feature generation on top of the parquet
candle datasets produced by Task 26B.  No training, no live data, no
lookahead.  Every feature exposes:

* ``event_time``       — when the market event occurred.
* ``available_at``     — when the feature was knowable from closed bars.
* ``value``            — the computed feature.

Public surface:

* :func:`build_features` — given a DataFrame of candles for one
  ``(symbol, resolution)``, return a DataFrame of causal features
  indexed by ``close_time``.
* :func:`align_mtf`     — causal as-of join of higher-TF features onto
  a lower-TF feature frame.
* :func:`build_dataset` — orchestrator that writes parquet + manifest.
"""

from app.ml.features import (  # noqa: F401
    FEATURE_DEFINITIONS,
    FeatureDefinition,
    build_features,
)
from app.ml.alignment import align_mtf  # noqa: F401
from app.ml.dataset import build_dataset  # noqa: F401
