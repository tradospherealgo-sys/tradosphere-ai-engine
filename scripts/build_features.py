"""Generate causal ML feature parquet from backfilled candle data (Task 26C)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.ml.dataset import build_dataset  # noqa: E402


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--symbols", default="BTCUSD,ETHUSD,XRPUSD")
    p.add_argument("--resolutions", default="5m,15m,1h,4h")
    p.add_argument("--candles-root", default=str(REPO_ROOT / "data" / "candles"))
    p.add_argument("--features-root", default=str(REPO_ROOT / "data" / "features"))
    args = p.parse_args()
    manifest = build_dataset(
        candles_root=Path(args.candles_root),
        features_root=Path(args.features_root),
        symbols=[s.strip() for s in args.symbols.split(",") if s.strip()],
        resolutions=[r.strip() for r in args.resolutions.split(",") if r.strip()],
    )
    for d in manifest["datasets"]:
        print(
            f"[OK] {d['symbol']:7} {d['resolution']:4} rows={d['row_count']:>6} "
            f"warmup_dropped={d['warmup_rows_dropped']}"
        )
    out = Path(args.features_root) / "manifest.json"
    print(f"\nmanifest: {out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
