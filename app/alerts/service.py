"""Deduplicated persistent operational, risk, signal, and health alerting service."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import logging
from typing import Any, Literal
import uuid

from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.exc import SQLAlchemyError

from app.alerts.notifier import AlertNotifier
from app.database.models import SystemAlertRecord
from app.database.session import DatabaseManager

logger = logging.getLogger(__name__)

AlertCategory = Literal[
    "SIGNAL",
    "RISK",
    "DATA_QUALITY",
    "WORKER",
    "WEBSOCKET",
    "DATABASE",
    "PAPER",
    "SYSTEM",
]
AlertSeverity = Literal["INFO", "WARNING", "ERROR", "CRITICAL"]
AlertStatus = Literal["ACTIVE", "ACKNOWLEDGED", "RESOLVED"]


class SystemAlertItem(BaseModel):
    """Serialized alert item returned by API and UI."""

    id: str
    alert_key: str
    category: AlertCategory
    severity: AlertSeverity
    symbol: str | None = None
    title: str
    message: str
    status: AlertStatus
    occurrence_count: int
    first_seen_at: datetime
    last_seen_at: datetime
    resolved_at: datetime | None = None
    metadata: dict[str, Any] | None = None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_item(rec: SystemAlertRecord) -> SystemAlertItem:
    return SystemAlertItem(
        id=rec.id,
        alert_key=rec.alert_key,
        category=rec.category,  # type: ignore[arg-type]
        severity=rec.severity,  # type: ignore[arg-type]
        symbol=rec.symbol,
        title=rec.title,
        message=rec.message,
        status=rec.status,  # type: ignore[arg-type]
        occurrence_count=rec.occurrence_count,
        first_seen_at=rec.first_seen_at,
        last_seen_at=rec.last_seen_at,
        resolved_at=rec.resolved_at,
        metadata=rec.metadata_json,
    )


class AlertService:
    """Deduplicated alert manager with PostgreSQL persistence and bounded memory fallback."""

    def __init__(
        self,
        *,
        database_manager: DatabaseManager | None = None,
        max_memory_alerts: int = 200,
        notifier: AlertNotifier | None = None,
    ) -> None:
        self._db = database_manager
        self.notifier = notifier
        self._max_memory = max_memory_alerts
        self._memory_by_key: dict[str, SystemAlertItem] = {}
        self._memory_order: deque[str] = deque()

    def _use_db(self) -> bool:
        if self._db is None or not self._db.enabled:
            return False
        return self._db.ensure_connected().connected

    def _upsert_memory(
        self,
        *,
        alert_key: str,
        category: AlertCategory,
        severity: AlertSeverity,
        title: str,
        message: str,
        symbol: str | None,
        metadata: dict[str, Any] | None,
        now: datetime,
    ) -> SystemAlertItem:
        existing = self._memory_by_key.get(alert_key)
        if existing is not None:
            updated = existing.model_copy(
                update={
                    "category": category,
                    "severity": severity,
                    "symbol": symbol,
                    "title": title,
                    "message": message,
                    "status": "ACTIVE" if existing.status == "RESOLVED" else existing.status,
                    "occurrence_count": existing.occurrence_count + 1,
                    "last_seen_at": now,
                    "resolved_at": None,
                    "metadata": metadata,
                }
            )
            self._memory_by_key[alert_key] = updated
            return updated

        item = SystemAlertItem(
            id=str(uuid.uuid4()),
            alert_key=alert_key,
            category=category,
            severity=severity,
            symbol=symbol,
            title=title,
            message=message,
            status="ACTIVE",
            occurrence_count=1,
            first_seen_at=now,
            last_seen_at=now,
            resolved_at=None,
            metadata=metadata,
        )
        self._memory_by_key[alert_key] = item
        self._memory_order.append(alert_key)
        while len(self._memory_order) > self._max_memory:
            evicted = self._memory_order.popleft()
            self._memory_by_key.pop(evicted, None)
        return item

    def raise_alert(
        self,
        *,
        alert_key: str,
        category: AlertCategory,
        severity: AlertSeverity,
        title: str,
        message: str,
        symbol: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SystemAlertItem:
        """Create or deduplicate an alert by alert_key."""
        now = _utc_now()
        clean_key = alert_key.strip()[:128]
        item = self._upsert_memory(
            alert_key=clean_key,
            category=category,
            severity=severity,
            title=title[:200],
            message=message[:2000],
            symbol=symbol,
            metadata=metadata,
            now=now,
        )
        if self.notifier is not None:
            # Push WARNING+ alerts off-box (deduplicated, non-blocking, never raises).
            try:
                self.notifier.notify(
                    key=clean_key, severity=severity, title=title[:200], message=message[:1000]
                )
            except Exception as exc:  # pragma: no cover - notifier is defensive already
                logger.warning("Alert notifier error (%s)", type(exc).__name__)
        if not self._use_db():
            return item

        assert self._db is not None
        try:
            with self._db.session() as session:
                rec = session.scalar(
                    select(SystemAlertRecord).where(
                        SystemAlertRecord.alert_key == clean_key
                    )
                )
                if rec is not None:
                    rec.category = category
                    rec.severity = severity
                    rec.symbol = symbol
                    rec.title = title[:200]
                    rec.message = message[:2000]
                    if rec.status == "RESOLVED":
                        rec.status = "ACTIVE"
                    rec.occurrence_count += 1
                    rec.last_seen_at = now
                    rec.resolved_at = None
                    rec.metadata_json = metadata
                    session.flush()
                    return _to_item(rec)

                rec = SystemAlertRecord(
                    alert_key=clean_key,
                    category=category,
                    severity=severity,
                    symbol=symbol,
                    title=title[:200],
                    message=message[:2000],
                    status="ACTIVE",
                    occurrence_count=1,
                    first_seen_at=now,
                    last_seen_at=now,
                    metadata_json=metadata,
                )
                session.add(rec)
                session.flush()
                return _to_item(rec)
        except (SQLAlchemyError, RuntimeError) as exc:
            logger.warning("Alert persistence fallback (%s)", type(exc).__name__)
            return item

    def _notify_resolved(self, key: str, severity: str, title: str) -> None:
        """Recovery notice for an alert that was pushed off-box (WARNING and above)."""
        if self.notifier is None or str(severity).upper() not in {"WARNING", "ERROR", "CRITICAL"}:
            return
        try:
            self.notifier.notify(
                key=f"resolved:{key}", severity="INFO", title=f"Resolved: {title[:180]}",
                message="The condition has cleared.", force=True,
            )
        except Exception as exc:  # pragma: no cover - notifier is defensive already
            logger.warning("Alert notifier error (%s)", type(exc).__name__)

    def resolve_alert(self, alert_key: str) -> SystemAlertItem | None:
        """Mark an active/acknowledged alert resolved without duplicating records."""
        now = _utc_now()
        clean_key = alert_key.strip()[:128]
        mem = self._memory_by_key.get(clean_key)
        if mem is not None and mem.status != "RESOLVED":
            self._notify_resolved(clean_key, mem.severity, mem.title)
            mem = mem.model_copy(update={"status": "RESOLVED", "resolved_at": now})
            self._memory_by_key[clean_key] = mem
            notified = True
        else:
            notified = False

        if not self._use_db():
            return mem

        assert self._db is not None
        try:
            with self._db.session() as session:
                rec = session.scalar(
                    select(SystemAlertRecord).where(
                        SystemAlertRecord.alert_key == clean_key
                    )
                )
                if rec is None:
                    return mem
                if rec.status != "RESOLVED":
                    if not notified:
                        self._notify_resolved(clean_key, rec.severity, rec.title)
                    rec.status = "RESOLVED"
                    rec.resolved_at = now
                    session.flush()
                return _to_item(rec)
        except (SQLAlchemyError, RuntimeError) as exc:
            logger.warning("Resolve alert DB fallback (%s)", type(exc).__name__)
            return mem

    def acknowledge_alert(self, alert_id: str) -> SystemAlertItem | None:
        """Acknowledge an alert by ID."""
        for key, item in self._memory_by_key.items():
            if item.id == alert_id:
                updated = item.model_copy(update={"status": "ACKNOWLEDGED"})
                self._memory_by_key[key] = updated
                if not self._use_db():
                    return updated

        if not self._use_db():
            return None

        assert self._db is not None
        try:
            with self._db.session() as session:
                rec = session.scalar(
                    select(SystemAlertRecord).where(SystemAlertRecord.id == alert_id)
                )
                if rec is None:
                    return None
                if rec.status == "ACTIVE":
                    rec.status = "ACKNOWLEDGED"
                    session.flush()
                return _to_item(rec)
        except (SQLAlchemyError, RuntimeError) as exc:
            logger.warning("Acknowledge alert DB fallback (%s)", type(exc).__name__)
            return None

    def resolve_alert_by_id(self, alert_id: str) -> SystemAlertItem | None:
        """Resolve an alert by ID."""
        now = _utc_now()
        for key, item in self._memory_by_key.items():
            if item.id == alert_id:
                updated = item.model_copy(
                    update={"status": "RESOLVED", "resolved_at": now}
                )
                self._memory_by_key[key] = updated
                if not self._use_db():
                    return updated

        if not self._use_db():
            return None

        assert self._db is not None
        try:
            with self._db.session() as session:
                rec = session.scalar(
                    select(SystemAlertRecord).where(SystemAlertRecord.id == alert_id)
                )
                if rec is None:
                    return None
                rec.status = "RESOLVED"
                rec.resolved_at = now
                session.flush()
                return _to_item(rec)
        except (SQLAlchemyError, RuntimeError) as exc:
            logger.warning("Resolve alert by id DB fallback (%s)", type(exc).__name__)
            return None

    def list_alerts(
        self,
        *,
        status: AlertStatus | None = None,
        category: AlertCategory | None = None,
        severity: AlertSeverity | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[SystemAlertItem], int]:
        if self._use_db():
            assert self._db is not None
            try:
                with self._db.session() as session:
                    filters: list[Any] = []
                    if status is not None:
                        filters.append(SystemAlertRecord.status == status)
                    if category is not None:
                        filters.append(SystemAlertRecord.category == category)
                    if severity is not None:
                        filters.append(SystemAlertRecord.severity == severity)
                    total = int(
                        session.scalar(
                            select(func.count(SystemAlertRecord.id)).where(*filters)
                        )
                        or 0
                    )
                    rows = list(
                        session.scalars(
                            select(SystemAlertRecord)
                            .where(*filters)
                            .order_by(desc(SystemAlertRecord.last_seen_at))
                            .limit(limit)
                            .offset(offset)
                        )
                    )
                    return [_to_item(r) for r in rows], total
            except (SQLAlchemyError, RuntimeError) as exc:
                logger.warning("List alerts DB fallback (%s)", type(exc).__name__)

        items = list(self._memory_by_key.values())
        if status is not None:
            items = [i for i in items if i.status == status]
        if category is not None:
            items = [i for i in items if i.category == category]
        if severity is not None:
            items = [i for i in items if i.severity == severity]
        items.sort(key=lambda i: i.last_seen_at, reverse=True)
        return items[offset : offset + limit], len(items)
