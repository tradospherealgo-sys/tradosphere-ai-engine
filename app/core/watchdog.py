"""In-process health watchdog: turns readiness transitions into alerts.

Every ``interval`` seconds it evaluates readiness. After ``unhealthy_after``
consecutive unhealthy evaluations it raises a CRITICAL ``SYSTEM`` alert (which the
outbound notifier pushes off-box); when the service becomes ready again it resolves
that alert and sends a recovery notice. Process death is covered by the external
supervisor (scripts/supervisor.py), not by this loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any, Callable

from app.core.health import ReadinessReport

logger = logging.getLogger(__name__)

_ALERT_KEY = "system:readiness"


class HealthWatchdog:
    def __init__(
        self,
        *,
        evaluate: Callable[[], Any],
        alert_service: Any,
        interval_seconds: float = 60.0,
        unhealthy_after: int = 2,
    ) -> None:
        self._evaluate = evaluate
        self._alerts = alert_service
        self._interval = interval_seconds
        self._unhealthy_after = max(1, unhealthy_after)
        self._task: asyncio.Task[None] | None = None
        self.consecutive_unhealthy = 0
        self.alert_active = False
        self.last_report: ReadinessReport | None = None
        self.evaluations_total = 0

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="health-watchdog")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def _run(self) -> None:
        while True:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # the watchdog itself must never die
                logger.warning("Health watchdog evaluation failed (%s)", type(exc).__name__)
            await asyncio.sleep(self._interval)

    async def check_once(self) -> ReadinessReport:
        result = self._evaluate()
        report: ReadinessReport = await result if asyncio.iscoroutine(result) else result
        self.last_report = report
        self.evaluations_total += 1
        failing = [c for c in report.checks if c.essential and c.state == "fail"]

        if report.status == "unhealthy":
            self.consecutive_unhealthy += 1
            if self.consecutive_unhealthy >= self._unhealthy_after and not self.alert_active:
                summary = "; ".join(f"{c.name}: {c.detail or c.state}" for c in failing)[:900]
                logger.error("Service unhealthy: %s", summary)
                await asyncio.to_thread(
                    self._alerts.raise_alert,
                    alert_key=_ALERT_KEY,
                    category="SYSTEM",
                    severity="CRITICAL",
                    title="Tradosphere is unhealthy",
                    message=summary or "essential dependency failing",
                )
                self.alert_active = True
        else:
            self.consecutive_unhealthy = 0
            if self.alert_active:
                logger.info("Service recovered (status=%s)", report.status)
                await asyncio.to_thread(self._alerts.resolve_alert, _ALERT_KEY)
                notifier = getattr(self._alerts, "notifier", None)
                if notifier is not None:
                    notifier.notify(
                        key="system:recovered",
                        severity="WARNING",
                        title="Tradosphere recovered",
                        message=f"Readiness restored (status={report.status})",
                        force=True,
                    )
                self.alert_active = False
        await self._check_order_flow(report)
        return report

    async def _check_order_flow(self, report: ReadinessReport) -> None:
        """Non-essential feed: alert (WARNING) on a failed order-flow feed, resolve on recovery."""
        chk = next((c for c in report.checks if c.name == "order_flow"), None)
        if chk is None or chk.state == "disabled":
            return
        if chk.state == "fail":
            self._order_flow_fail_streak = getattr(self, "_order_flow_fail_streak", 0) + 1
            if self._order_flow_fail_streak >= self._unhealthy_after and not getattr(self, "_order_flow_alert", False):
                logger.error("Order-flow feed failing: %s", chk.detail or chk.state)
                await asyncio.to_thread(
                    self._alerts.raise_alert,
                    alert_key="system:order_flow",
                    category="SYSTEM",
                    severity="WARNING",
                    title="Live order-flow feed is not operating",
                    message=(chk.detail or "feed failed")[:500],
                )
                self._order_flow_alert = True
        else:
            self._order_flow_fail_streak = 0
            if getattr(self, "_order_flow_alert", False):
                await asyncio.to_thread(self._alerts.resolve_alert, "system:order_flow")
                self._order_flow_alert = False
