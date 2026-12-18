"""72-hour continuous endurance monitor for Tradosphere AI.

Polls the running backend API and logs continuous stability metrics to logs/soak_72h.jsonl:
- Uptime (tracks continuous elapsed hours; resets/flags interruptions)
- Worker health & restart counts
- WebSocket disconnections & reconnect counts
- Missing & pending candle counts
- Database readiness & failed writes
- Memory (RSS MB) & CPU (%)
- Paper-trading consistency & active alert counts

Does NOT fabricate 72-hour completion. Requires 72 continuous hours of recorded samples.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import time
import urllib.error
import urllib.request


_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _fetch_json(url: str, timeout: float = 5.0) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with _LOCAL_OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run_soak_monitor(
    *,
    base_url: str,
    interval_seconds: float,
    log_path: Path,
    max_iterations: int | None,
) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    iteration = 0
    while max_iterations is None or iteration < max_iterations:
        iteration += 1
        now = datetime.now(timezone.utc)
        entry: dict = {"timestamp": now.isoformat(), "iteration": iteration, "ok": True}
        try:
            soak = _fetch_json(f"{base_url}/monitoring/soak")
            md = _fetch_json(f"{base_url}/health/market-data")
            paper = _fetch_json(f"{base_url}/paper/account")
            alerts = _fetch_json(f"{base_url}/alerts?status=ACTIVE&limit=10")

            entry.update(
                {
                    "uptime_hours": soak.get("uptime_hours"),
                    "soak_72h_completed": soak.get("soak_72h_completed"),
                    "rss_mb": soak.get("current_rss_mb"),
                    "peak_rss_mb": soak.get("peak_rss_mb"),
                    "cpu_pct": soak.get("current_cpu_pct"),
                    "ws_status": md.get("websocket_transport", {}).get("status"),
                    "ws_reconnects": md.get("websocket_transport", {}).get("reconnect_count"),
                    "pending_candles": md.get("candle_integrity", {}).get(
                        "total_pending_confirmation"
                    ),
                    "missing_candles": md.get("candle_integrity", {}).get(
                        "total_missing_intervals"
                    ),
                    "db_status": md.get("persistence", {}).get("status"),
                    "db_failed_writes": md.get("persistence", {}).get("failed_writes"),
                    "workers": md.get("workers", {}),
                    "paper_equity": paper.get("equity"),
                    "paper_funding_pnl": paper.get("total_funding_pnl"),
                    "paper_open_positions": paper.get("open_positions_count"),
                    "active_alerts": alerts.get("total"),
                }
            )
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            entry["ok"] = False
            entry["error"] = f"{type(exc).__name__}: {exc}"

        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=True) + "\n")

        if max_iterations is not None and iteration >= max_iterations:
            break
        time.sleep(interval_seconds)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Tradosphere AI 72-hour soak monitor")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--interval", type=float, default=60.0)
    parser.add_argument("--log-file", default="logs/soak_72h.jsonl")
    parser.add_argument("--max-iterations", type=int, default=None)
    args = parser.parse_args()
    return run_soak_monitor(
        base_url=args.base_url.rstrip("/"),
        interval_seconds=args.interval,
        log_path=Path(args.log_file),
        max_iterations=args.max_iterations,
    )


if __name__ == "__main__":
    raise SystemExit(main())
