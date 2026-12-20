"""Truthful liveness / readiness evaluation.

* Liveness: the process and its event loop respond. Nothing else.
* Readiness: every *essential* dependency that is enabled is working.
  Essential: PostgreSQL (when enabled), market data REST + WebSocket + workers +
  feed freshness (when enabled), the strategy monitor loop (when enabled).
  Non-essential subsystems (AI provider, backtest worker) are reported but can
  only make the result ``degraded``, never ``unhealthy``.

The service must never report healthy while an essential dependency is down.
"""

from __future__ import annotations

from datetime import datetime, timezone
import time
from typing import Any, Literal

from pydantic import BaseModel

CheckState = Literal["ok", "warn", "fail", "disabled"]
OverallState = Literal["healthy", "degraded", "unhealthy"]

_PROCESS_STARTED_MONOTONIC = time.monotonic()


class HealthCheck(BaseModel):
    name: str
    state: CheckState
    essential: bool
    detail: str | None = None


class ReadinessReport(BaseModel):
    status: OverallState
    ready: bool
    checked_at: datetime
    uptime_seconds: float
    checks: list[HealthCheck]


def _db_check(db_mgr: Any, settings: Any) -> HealthCheck:
    if not getattr(settings, "database_enabled", False) or db_mgr is None or not db_mgr.enabled:
        return HealthCheck(name="database", state="disabled", essential=False)
    status = db_mgr.get_status()
    if status.connected:
        return HealthCheck(name="database", state="ok", essential=True)
    return HealthCheck(
        name="database",
        state="fail",
        essential=True,
        detail=f"PostgreSQL {status.status}: {status.last_error or 'not connected'}",
    )


def _market_data_checks(md: Any, settings: Any) -> list[HealthCheck]:
    if md is None or not getattr(settings, "market_data_enabled", False):
        return [HealthCheck(name="market_data", state="disabled", essential=False)]
    h = md.get_health_status()
    checks: list[HealthCheck] = []

    rest = h.exchange_connectivity
    rest_state: CheckState = (
        "ok" if rest.status == "connected" else "warn" if rest.status == "degraded" else "fail"
    )
    checks.append(
        HealthCheck(
            name="exchange_rest",
            state=rest_state,
            essential=True,
            detail=None
            if rest_state == "ok"
            else (rest.last_discovery_error or rest.last_backfill_error or rest.status),
        )
    )

    ws = h.websocket_transport
    ws_state: CheckState = (
        "ok" if ws.status == "connected" else "warn" if ws.status == "reconnecting" else "fail"
    )
    checks.append(
        HealthCheck(
            name="exchange_websocket",
            state=ws_state,
            essential=True,
            detail=None if ws_state == "ok" else (ws.last_error or ws.status),
        )
    )

    feeds = h.feed_statuses
    stale = [f"{f.symbol}:{f.resolution}" for f in feeds if f.is_stale]
    if not feeds:
        feed_state: CheckState = "fail"
        feed_detail: str | None = "no subscribed market-data feeds"
    elif len(stale) == len(feeds):
        feed_state, feed_detail = "fail", f"all {len(feeds)} feeds stale"
    elif stale:
        feed_state, feed_detail = "warn", f"stale feeds: {', '.join(stale[:6])}"
    else:
        feed_state, feed_detail = "ok", None
    checks.append(HealthCheck(name="market_data_freshness", state=feed_state, essential=True, detail=feed_detail))

    w = h.workers
    dead = [
        name
        for name, running in (
            ("ws_consumer", w.ws_consumer_running),
            ("ws_persist", w.ws_persist_worker_running),
            ("backfill", w.backfill_worker_running),
        )
        if not running
    ]
    checks.append(
        HealthCheck(
            name="market_data_workers",
            state="fail" if dead else "ok",
            essential=True,
            detail=f"not running: {', '.join(dead)}" if dead else None,
        )
    )
    checks.append(
        HealthCheck(
            name="strategy_warmup",
            state="ok" if h.warmup_ready else "warn",
            essential=False,
            detail=None if h.warmup_ready else "indicator warm-up incomplete",
        )
    )
    return checks


def _monitor_check(monitor: Any, settings: Any) -> HealthCheck:
    if (
        monitor is None
        or not getattr(settings, "strategy_monitor_enabled", False)
        or not getattr(settings, "market_data_enabled", False)
    ):
        return HealthCheck(name="strategy_monitor", state="disabled", essential=False)
    st = monitor.get_status()
    if st.is_running:
        return HealthCheck(name="strategy_monitor", state="ok", essential=True)
    return HealthCheck(
        name="strategy_monitor",
        state="fail",
        essential=True,
        detail=st.last_error or "strategy monitor loop is not running",
    )


def _ai_check(ai_service: Any, settings: Any) -> HealthCheck:
    if not getattr(settings, "ai_enabled", False):
        return HealthCheck(name="ai_provider", state="disabled", essential=False)
    reg = getattr(ai_service, "provider_registry", None)
    if reg is None:
        return HealthCheck(name="ai_provider", state="warn", essential=False, detail="AI service not initialised")
    active = reg.active_provider_id
    if active == "disabled":
        return HealthCheck(name="ai_provider", state="warn", essential=False, detail="no AI provider selected")
    item = next((p for p in reg.list_statuses() if p.provider_id == active), None)
    if item is not None and item.last_health_ok is False:
        return HealthCheck(name="ai_provider", state="warn", essential=False, detail=item.last_error)
    return HealthCheck(name="ai_provider", state="ok", essential=False, detail=active)


def _order_flow_check(svc: Any, settings: Any) -> HealthCheck:
    """Live order-flow feed. Non-essential: its loss degrades intelligence only,
    but it must never be reported healthy while the feed is not delivering data."""
    if svc is None or not getattr(settings, "live_order_flow_enabled", True):
        return HealthCheck(name="order_flow", state="disabled", essential=False)
    snap = svc.health_snapshot()  # in-memory only; never blocks
    st = snap.get("state", "unknown")
    feed = snap.get("feed", {})
    detail = (
        f"state={st} last_message_age_s={feed.get('last_message_age_seconds')} "
        f"consecutive_failures={feed.get('consecutive_failures')}/{feed.get('max_reconnect_attempts')} "
        f"reconnects={feed.get('reconnects_total')} last_error={feed.get('last_error_type')} "
        f"consumer_alive={snap.get('consumer_alive')}"
    )
    warm = snap.get("warmup") or {}
    if warm:
        detail += " warmup=" + ",".join(
            f"{tf}:{'ready' if w['ready'] else 'eta' + str(int(w['eta_seconds'])) + 's'}" for tf, w in warm.items()
        )
    mapping: dict[str, CheckState] = {
        "healthy": "ok",
        "connecting": "warn",
        "reconnecting": "warn",
        "degraded": "warn",
        "disconnected": "fail",
        "failed": "fail",
    }
    state = mapping.get(st, "warn")
    return HealthCheck(name="order_flow", state=state, essential=False, detail=detail)


def evaluate_readiness(state: Any, settings: Any) -> ReadinessReport:
    """Compute readiness from ``app.state`` services. Never raises."""
    checks: list[HealthCheck] = []
    for builder in (
        lambda: [_db_check(getattr(state, "database_manager", None), settings)],
        lambda: _market_data_checks(getattr(state, "market_data_service", None), settings),
        lambda: [_monitor_check(getattr(state, "strategy_monitor", None), settings)],
        lambda: [_ai_check(getattr(state, "ai_service", None), settings)],
        lambda: [_order_flow_check(getattr(state, "live_order_flow_service", None), settings)],
    ):
        try:
            checks.extend(builder())
        except Exception as exc:  # a broken health probe is itself a failure
            checks.append(
                HealthCheck(name="health_probe", state="fail", essential=True, detail=type(exc).__name__)
            )

    if any(c.essential and c.state == "fail" for c in checks):
        overall: OverallState = "unhealthy"
    elif any(c.state in {"warn", "fail"} for c in checks):
        overall = "degraded"
    else:
        overall = "healthy"
    return ReadinessReport(
        status=overall,
        ready=overall != "unhealthy" and not any(c.essential and c.state == "warn" for c in checks),
        checked_at=datetime.now(timezone.utc),
        uptime_seconds=round(time.monotonic() - _PROCESS_STARTED_MONOTONIC, 1),
        checks=checks,
    )
