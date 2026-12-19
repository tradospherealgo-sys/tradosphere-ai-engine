"""Generate causal Phase 1 ML triple-barrier labels (Task 26F).

Reads verified promoted candle and feature Parquets from ``data/candles/`` and
``data/features/`` (read-only) and writes production labels, walk-forward
split metadata, sensitivity analyses, coverage report, and manifest under
``data/labels/``.

No model training, no live API calls, no trading operations.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.ml.labeling import (  # noqa: E402
    PHASE1_SYMBOLS,
    PHASE1_TIMEFRAMES,
    build_label_datasets,
)

logger = logging.getLogger("generate_labels")


def main() -> int:
    parser = argparse.ArgumentParser(description="Task 26F causal ML label generator")
    parser.add_argument("--symbols", default=",".join(PHASE1_SYMBOLS))
    parser.add_argument("--timeframes", default=",".join(PHASE1_TIMEFRAMES))
    parser.add_argument("--candles-root", default=str(REPO_ROOT / "data" / "candles"))
    parser.add_argument("--features-root", default=str(REPO_ROOT / "data" / "features"))
    parser.add_argument("--labels-root", default=str(REPO_ROOT / "data" / "labels"))
    parser.add_argument("--skip-sensitivity", action="store_true")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()

    logging.basicConfig(
        level=args.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    timeframes = [t.strip() for t in args.timeframes.split(",") if t.strip()]
    bad_syms = [s for s in symbols if s not in PHASE1_SYMBOLS]
    bad_tfs = [t for t in timeframes if t not in PHASE1_TIMEFRAMES]
    if bad_syms or bad_tfs:
        logger.error(
            "out of Phase 1 scope (symbols=%s, timeframes=%s); allowed symbols=%s timeframes=%s",
            bad_syms, bad_tfs, PHASE1_SYMBOLS, PHASE1_TIMEFRAMES,
        )
        return 2

    try:
        manifest = build_label_datasets(
            candles_root=Path(args.candles_root),
            features_root=Path(args.features_root),
            labels_root=Path(args.labels_root),
            symbols=symbols,
            timeframes=timeframes,
            run_sensitivity=not args.skip_sensitivity,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("label generation failed: %s: %s", type(exc).__name__, exc)
        return 1

    for d in manifest["production_datasets"]:
        s = d["summary"]
        print(
            f"[OK] {d['symbol']:7} {d['timeframe']:3} H={d['horizon_bars']:2} "
            f"total={s['total_observations']:>6} valid={s['valid_rows']:>6} ({s['label_coverage_pct']:.2f}%) "
            f"L={s['long_pct_of_valid']:.2f}% S={s['short_pct_of_valid']:.2f}% N={s['neutral_pct_of_valid']:.2f}% "
            f"invalid={s['invalid_rows']}"
        )
    print(f"\nmanifest: {Path(args.labels_root) / 'manifest.json'}")
    print(f"canonical_content_sha256: {manifest['canonical_content_sha256']}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
