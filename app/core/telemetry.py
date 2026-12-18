"""Lightweight process telemetry, data retention cleanup, and 72h soak-test snapshots."""

from __future__ import annotations

import asyncio
from collections import deque
import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
import os
import sys
import time
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel
from sqlalchemy import delete, desc, func, select
from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings
from app.database.models import (
    AiResearchReportRecord,
    CandleRecord,
    PaperOrderRecord,
    PaperPositionRecord,
    RiskEventRecord,
    SoakHealthSnapshotRecord,
    StrategyEvaluationRecord,
    SystemAlertRecord,
    TradeJournalRecord,
)
from app.database.session import DatabaseManager

if TYPE_CHECKING:
    from app.paper_trading.service import PaperTradingService
    from app.services.market_data_service import MarketDataService
    from app.services.strategy_monitor import StrategyMonitorService

logger = logging.getLogger(__name__)


class ProcessResourceSample(BaseModel):
    """Lightweight OS process memory and CPU utilization snapshot.

    ``rss_mb`` is *current* resident memory on every platform (Windows working set,
    Linux VmRSS, macOS task resident size); ``rss_peak_mb`` is the OS-reported peak
    (PeakWorkingSetSize / VmHWM / ru_maxrss). ``cpu_pct`` is percent of one core.
    ``threads`` and ``open_handles`` are OS-level counts (None where unavailable).
    """

    rss_mb: float
    cpu_pct: float
    pid: int
    rss_peak_mb: float | None = None
    threads: int | None = None
    open_handles: int | None = None
    platform: str = sys.platform


class SoakSnapshotItem(BaseModel):
    """Single recorded telemetry snapshot for 72-hour endurance tracking."""

    recorded_at: datetime
    uptime_seconds: float
    rss_mb: float
    cpu_pct: float
    ws_status: str
    ws_reconnects: int
    db_status: str
    db_failed_writes: int
    pending_candles: int
    missing_candles: int
    open_paper_positions: int
    ws_queue_depth: int
    ws_persist_queue_depth: int = 0
    ws_persist_dropped_events: int = 0
    worker_states: dict[str, Any]


class SoakSummaryResponse(BaseModel):
    """72-hour continuous endurance readiness and live telemetry summary."""

    started_at: datetime
    uptime_seconds: float
    uptime_hours: float
    target_hours: float = 72.0
    soak_72h_completed: bool
    status_note: str
    current_rss_mb: float
    peak_rss_mb: float
    current_cpu_pct: float
    total_snapshots: int
    total_ws_reconnects: int
    total_db_failed_writes: int
    total_worker_restarts: int
    last_retention_cleanup_at: datetime | None = None
    last_retention_result: dict[str, int] | None = None
    latest_snapshot: SoakSnapshotItem | None = None
    recent_snapshots: list[SoakSnapshotItem] = []


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class _ProcTaskInfo(ctypes.Structure):  # macOS <sys/proc_info.h> struct proc_taskinfo
    _fields_ = [
        ("pti_virtual_size", ctypes.c_uint64),
        ("pti_resident_size", ctypes.c_uint64),
        ("pti_total_user", ctypes.c_uint64),
        ("pti_total_system", ctypes.c_uint64),
        ("pti_threads_user", ctypes.c_uint64),
        ("pti_threads_system", ctypes.c_uint64),
        ("pti_policy", ctypes.c_int32),
        ("pti_faults", ctypes.c_int32),
        ("pti_pageins", ctypes.c_int32),
        ("pti_cow_faults", ctypes.c_int32),
        ("pti_messages_sent", ctypes.c_int32),
        ("pti_messages_received", ctypes.c_int32),
        ("pti_syscalls_mach", ctypes.c_int32),
        ("pti_syscalls_unix", ctypes.c_int32),
        ("pti_csw", ctypes.c_int32),
        ("pti_threadnum", ctypes.c_int32),
        ("pti_numrunning", ctypes.c_int32),
        ("pti_priority", ctypes.c_int32),
    ]


_PROC_PIDTASKINFO = 4
_libproc = None


def _macos_task_info() -> _ProcTaskInfo | None:
    global _libproc
    try:
        if _libproc is None:
            _libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            _libproc.proc_pidinfo.argtypes = [
                ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int,
            ]
            _libproc.proc_pidinfo.restype = ctypes.c_int
        info = _ProcTaskInfo()
        size = ctypes.sizeof(info)
        if _libproc.proc_pidinfo(os.getpid(), _PROC_PIDTASKINFO, 0, ctypes.byref(info), size) == size:
            return info
    except Exception:
        return None
    return None


def _ru_maxrss_mb() -> float | None:
    try:
        import resource

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # macOS reports bytes, Linux/BSD kilobytes.
        return peak / (1024.0 * 1024.0) if sys.platform == "darwin" else peak / 1024.0
    except Exception:
        return None


def _posix_process_stats() -> tuple[float, float | None, int | None, int | None]:
    """(current RSS MB, peak RSS MB, OS threads, open file descriptors) on Linux/macOS."""
    current = 0.0
    peak: float | None = None
    threads: int | None = None
    handles: int | None = None
    status_path = "/proc/self/status"
    if os.path.exists(status_path):  # Linux
        try:
            with open(status_path, encoding="ascii", errors="replace") as fh:
                for line in fh:
                    key, _, rest = line.partition(":")
                    if key == "VmRSS":
                        current = int(rest.split()[0]) / 1024.0
                    elif key == "VmHWM":
                        peak = int(rest.split()[0]) / 1024.0
                    elif key == "Threads":
                        threads = int(rest.split()[0])
        except (OSError, ValueError, IndexError):
            pass
        fd_dir = "/proc/self/fd"
    else:  # macOS / BSD
        info = _macos_task_info() if sys.platform == "darwin" else None
        if info is not None:
            current = info.pti_resident_size / (1024.0 * 1024.0)
            threads = int(info.pti_threadnum)
        peak = _ru_maxrss_mb()
        if current <= 0.0 and peak is not None:
            current = peak  # last resort; labelled peak below as well
        fd_dir = "/dev/fd"
    try:
        handles = max(0, len(os.listdir(fd_dir)) - 1)  # minus the fd listdir itself opened
    except OSError:
        handles = None
    if peak is None or peak < current:
        peak = current
    return current, peak, threads, handles


def _posix_rss_mb() -> float:
    """Current resident memory in MB on Linux and macOS (0.0 if unknown)."""
    return _posix_process_stats()[0]


class _THREADENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD),
        ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", wintypes.LONG),
        ("tpDeltaPri", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
    ]


def _windows_thread_and_handle_counts() -> tuple[int | None, int | None]:
    threads: int | None = None
    handles: int | None = None
    try:
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        count = wintypes.DWORD()
        k32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetProcessHandleCount.restype = wintypes.BOOL
        if k32.GetProcessHandleCount(k32.GetCurrentProcess(), ctypes.byref(count)):
            handles = int(count.value)
        TH32CS_SNAPTHREAD = 0x00000004
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
        if snap and snap != wintypes.HANDLE(-1).value:
            try:
                entry = _THREADENTRY32()
                entry.dwSize = ctypes.sizeof(_THREADENTRY32)
                pid = os.getpid()
                n = 0
                ok = k32.Thread32First(snap, ctypes.byref(entry))
                while ok:
                    if entry.th32OwnerProcessID == pid:
                        n += 1
                    ok = k32.Thread32Next(snap, ctypes.byref(entry))
                threads = n
            finally:
                k32.CloseHandle(snap)
    except Exception:
        pass
    return threads, handles


def _filetime_to_seconds(ft: _FILETIME) -> float:
    ticks = (ft.dwHighDateTime << 32) | ft.dwLowDateTime
    return ticks / 10_000_000.0


class SystemTelemetryService:
    """Collects bounded resource/soak telemetry and enforces DB retention cleanup."""

    def __init__(
        self,
        *,
        settings: Settings,
        database_manager: DatabaseManager | None = None,
        market_data_service: MarketDataService | None = None,
        paper_trading_service: PaperTradingService | None = None,
        strategy_monitor: StrategyMonitorService | None = None,
        error_backoff_seconds: float = 2.0,
    ) -> None:
        self._settings = settings
        self._db = database_manager
        self._md = market_data_service
        self._paper = paper_trading_service
        self._monitor = strategy_monitor
        self._error_backoff_seconds = max(0.01, error_backoff_seconds)

        self._started_at = datetime.now(timezone.utc)
        self._started_mono = time.monotonic()
        self._last_cpu_mono: float | None = None
        self._last_cpu_proc_s: float | None = None
        self._peak_rss_mb: float = 0.0
        self._snapshots: deque[SoakSnapshotItem] = deque(maxlen=360)

        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._last_cleanup_at: datetime | None = None
        self._last_cleanup_result: dict[str, int] | None = None
        self._worker_restarts: int = 0
        self._last_worker_error: str | None = None

    def sample_process_resources(self) -> ProcessResourceSample:
        """Read current process RSS MB and CPU% without heavy external libraries."""
        rss_mb = 0.0
        peak_mb: float | None = None
        threads: int | None = None
        handles: int | None = None
        cpu_pct = 0.0
        pid = os.getpid()

        if sys.platform == "win32":
            try:
                k32 = ctypes.windll.kernel32
                k32.GetCurrentProcess.restype = wintypes.HANDLE
                handle = k32.GetCurrentProcess()

                counters = _PROCESS_MEMORY_COUNTERS()
                counters.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
                get_mem = getattr(k32, "K32GetProcessMemoryInfo", None) or ctypes.windll.psapi.GetProcessMemoryInfo
                get_mem.argtypes = [
                    wintypes.HANDLE,
                    ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
                    wintypes.DWORD,
                ]
                get_mem.restype = wintypes.BOOL
                if get_mem(handle, ctypes.byref(counters), counters.cb):
                    rss_mb = counters.WorkingSetSize / (1024.0 * 1024.0)
                    peak_mb = counters.PeakWorkingSetSize / (1024.0 * 1024.0)
                threads, handles = _windows_thread_and_handle_counts()

                creation = _FILETIME()
                exit_t = _FILETIME()
                kernel_t = _FILETIME()
                user_t = _FILETIME()
                k32.GetProcessTimes.argtypes = [
                    wintypes.HANDLE,
                    ctypes.POINTER(_FILETIME),
                    ctypes.POINTER(_FILETIME),
                    ctypes.POINTER(_FILETIME),
                    ctypes.POINTER(_FILETIME),
                ]
                k32.GetProcessTimes.restype = wintypes.BOOL
                if k32.GetProcessTimes(
                    handle,
                    ctypes.byref(creation),
                    ctypes.byref(exit_t),
                    ctypes.byref(kernel_t),
                    ctypes.byref(user_t),
                ):
                    total_proc_s = _filetime_to_seconds(kernel_t) + _filetime_to_seconds(
                        user_t
                    )
                    now_mono = time.monotonic()
                    if (
                        self._last_cpu_mono is not None
                        and self._last_cpu_proc_s is not None
                    ):
                        # Percent of one core, the same scale as the POSIX branch (and ps/top).
                        wall_dt = max(0.001, now_mono - self._last_cpu_mono)
                        cpu_pct = max(
                            0.0,
                            ((total_proc_s - self._last_cpu_proc_s) / wall_dt) * 100.0,
                        )
                    self._last_cpu_mono = now_mono
                    self._last_cpu_proc_s = total_proc_s
            except Exception:
                pass
        else:
            rss_mb, peak_mb, threads, handles = _posix_process_stats()
            try:
                proc_s = time.process_time()
                now_mono = time.monotonic()
                if self._last_cpu_mono is not None and self._last_cpu_proc_s is not None:
                    wall_dt = max(0.001, now_mono - self._last_cpu_mono)
                    cpu_pct = max(0.0, ((proc_s - self._last_cpu_proc_s) / wall_dt) * 100.0)
                self._last_cpu_mono = now_mono
                self._last_cpu_proc_s = proc_s
            except Exception:
                pass

        if rss_mb > self._peak_rss_mb:
            self._peak_rss_mb = rss_mb
        if peak_mb is None or peak_mb < rss_mb:
            peak_mb = max(rss_mb, self._peak_rss_mb)
        return ProcessResourceSample(
            rss_mb=round(rss_mb, 3),
            cpu_pct=round(cpu_pct, 3),
            pid=pid,
            rss_peak_mb=round(peak_mb, 3),
            threads=threads,
            open_handles=handles,
        )

    def capture_snapshot(self) -> SoakSnapshotItem:
        now = datetime.now(timezone.utc)
        uptime_s = max(0.0, time.monotonic() - self._started_mono)
        res = self.sample_process_resources()

        ws_status = "disabled"
        ws_reconnects = 0
        db_status = "disabled"
        db_failed_writes = 0
        pending_candles = 0
        missing_candles = 0
        ws_queue_depth = 0
        ws_persist_queue_depth = 0
        ws_persist_dropped_events = 0
        worker_states: dict[str, Any] = {}

        if self._md is not None:
            health = self._md.get_health_status()
            ws_status = health.websocket_transport.status
            ws_reconnects = health.websocket_transport.reconnect_count
            db_status = health.persistence.status
            db_failed_writes = health.persistence.failed_writes
            ws_persist_queue_depth = health.persistence.queue_depth
            ws_persist_dropped_events = health.persistence.dropped_events
            pending_candles = health.candle_integrity.total_pending_confirmation
            missing_candles = health.candle_integrity.total_missing_intervals
            ws_queue_depth = (
                self._md.ws_client._events.qsize()
                if hasattr(self._md.ws_client, "_events")
                else 0
            )
            worker_states = health.workers.model_dump(mode="json")
        # Stored inside worker_states_json so no schema migration is needed (F5).
        worker_states["_process"] = {
            "rss_peak_mb": res.rss_peak_mb,
            "threads": res.threads,
            "open_handles": res.open_handles,
        }

        if self._db is not None and self._db.enabled and db_status == "disabled":
            db_status = "connected" if self._db.ensure_connected().connected else "unavailable"

        open_positions = 0
        if self._paper is not None:
            try:
                _, total_open = self._paper.list_positions(status="OPEN", limit=1, offset=0)
                open_positions = total_open
            except Exception:
                open_positions = 0

        snap = SoakSnapshotItem(
            recorded_at=now,
            uptime_seconds=round(uptime_s, 3),
            rss_mb=res.rss_mb,
            cpu_pct=res.cpu_pct,
            ws_status=ws_status,
            ws_reconnects=ws_reconnects,
            db_status=db_status,
            db_failed_writes=db_failed_writes,
            pending_candles=pending_candles,
            missing_candles=missing_candles,
            open_paper_positions=open_positions,
            ws_queue_depth=ws_queue_depth,
            ws_persist_queue_depth=ws_persist_queue_depth,
            ws_persist_dropped_events=ws_persist_dropped_events,
            worker_states=worker_states,
        )
        self._snapshots.appendleft(snap)

        if (
            self._db is not None
            and self._db.enabled
            and self._db.ensure_connected().connected
        ):
            try:
                with self._db.session() as session:
                    session.add(
                        SoakHealthSnapshotRecord(
                            recorded_at=snap.recorded_at,
                            uptime_seconds=Decimal(str(snap.uptime_seconds)),
                            rss_mb=Decimal(str(snap.rss_mb)),
                            cpu_pct=Decimal(str(snap.cpu_pct)),
                            ws_status=snap.ws_status,
                            ws_reconnects=snap.ws_reconnects,
                            db_status=snap.db_status,
                            db_failed_writes=snap.db_failed_writes,
                            pending_candles=snap.pending_candles,
                            missing_candles=snap.missing_candles,
                            open_paper_positions=snap.open_paper_positions,
                            ws_queue_depth=snap.ws_queue_depth,
                            worker_states_json=snap.worker_states,
                        )
                    )
            except (SQLAlchemyError, RuntimeError) as exc:
                logger.warning("Soak snapshot DB persist skipped (%s)", type(exc).__name__)

        return snap

    def _delete_in_batches(
        self,
        *,
        model_cls: Any,
        where_clauses: tuple[Any, ...],
        batch_size: int,
        max_batches: int = 10,
    ) -> int:
        """Delete eligible operational rows in small indexed batches to minimize DB locks."""
        assert self._db is not None
        deleted_total = 0
        for _ in range(max_batches):
            with self._db.session() as session:
                ids = list(
                    session.scalars(
                        select(model_cls.id).where(*where_clauses).limit(batch_size)
                    )
                )
                if not ids:
                    break
                res = session.execute(
                    delete(model_cls).where(model_cls.id.in_(ids))
                )
                batch_deleted = int(res.rowcount or 0)
                deleted_total += batch_deleted
                if len(ids) < batch_size:
                    break
        return deleted_total

    def run_retention_cleanup(self) -> dict[str, int]:
        """Prune transient operational records in bounded batches; never delete audit/financial history."""
        empty = {
            "soak_deleted": 0,
            "alerts_deleted": 0,
            "provisional_deleted": 0,
            "stale_evaluations_deleted": 0,
        }
        if (
            self._db is None
            or not self._db.enabled
            or not self._db.ensure_connected().connected
        ):
            return empty

        now = datetime.now(timezone.utc)
        soak_cutoff = now - timedelta(days=self._settings.retention_soak_days)
        alert_cutoff = now - timedelta(days=self._settings.retention_resolved_alerts_days)
        prov_cutoff = now - timedelta(hours=self._settings.retention_provisional_candle_hours)
        eval_cutoff = now - timedelta(days=self._settings.retention_no_trade_evaluations_days)
        batch_size = self._settings.retention_batch_size

        try:
            soak_deleted = self._delete_in_batches(
                model_cls=SoakHealthSnapshotRecord,
                where_clauses=(SoakHealthSnapshotRecord.recorded_at < soak_cutoff,),
                batch_size=batch_size,
            )
            alerts_deleted = self._delete_in_batches(
                model_cls=SystemAlertRecord,
                where_clauses=(
                    SystemAlertRecord.status == "RESOLVED",
                    SystemAlertRecord.resolved_at.is_not(None),
                    SystemAlertRecord.resolved_at < alert_cutoff,
                ),
                batch_size=batch_size,
            )
            provisional_deleted = self._delete_in_batches(
                model_cls=CandleRecord,
                where_clauses=(
                    CandleRecord.is_complete.is_(False),
                    CandleRecord.is_provisional.is_(True),
                    CandleRecord.updated_at < prov_cutoff,
                ),
                batch_size=batch_size,
            )
            # Only delete live unreferenced NO_TRADE evaluations; never delete journal/paper/risk/backtest links.
            stale_evals_deleted = self._delete_in_batches(
                model_cls=StrategyEvaluationRecord,
                where_clauses=(
                    StrategyEvaluationRecord.direction == "NO_TRADE",
                    StrategyEvaluationRecord.backtest_run_id.is_(None),
                    StrategyEvaluationRecord.evaluation_time < eval_cutoff,
                    ~StrategyEvaluationRecord.id.in_(
                        select(TradeJournalRecord.evaluation_id)
                    ),
                    ~StrategyEvaluationRecord.id.in_(
                        select(PaperPositionRecord.evaluation_id).where(
                            PaperPositionRecord.evaluation_id.is_not(None)
                        )
                    ),
                    ~StrategyEvaluationRecord.id.in_(
                        select(PaperOrderRecord.evaluation_id).where(
                            PaperOrderRecord.evaluation_id.is_not(None)
                        )
                    ),
                    ~StrategyEvaluationRecord.id.in_(
                        select(RiskEventRecord.evaluation_id).where(
                            RiskEventRecord.evaluation_id.is_not(None)
                        )
                    ),
                    ~StrategyEvaluationRecord.id.in_(
                        select(AiResearchReportRecord.evaluation_id).where(
                            AiResearchReportRecord.evaluation_id.is_not(None)
                        )
                    ),
                ),
                batch_size=batch_size,
            )
            result = {
                "soak_deleted": soak_deleted,
                "alerts_deleted": alerts_deleted,
                "provisional_deleted": provisional_deleted,
                "stale_evaluations_deleted": stale_evals_deleted,
            }
            self._last_cleanup_at = now
            self._last_cleanup_result = result
            return result
        except (SQLAlchemyError, RuntimeError) as exc:
            logger.warning("Retention cleanup skipped (%s)", type(exc).__name__)
            return empty

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(self._loop(), name="soak-telemetry-worker")

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def _loop(self) -> None:
        attempt = 0
        try:
            while not self._stopping:
                try:
                    await asyncio.sleep(self._settings.soak_snapshot_interval_seconds)
                    if self._stopping:
                        break
                    if self._db is not None and self._db.enabled:
                        await self._db.run_in_thread(self.capture_snapshot)
                    else:
                        self.capture_snapshot()

                    if (
                        self._last_cleanup_at is None
                        or (datetime.now(timezone.utc) - self._last_cleanup_at)
                        >= timedelta(hours=self._settings.retention_interval_hours)
                    ):
                        if self._db is not None and self._db.enabled:
                            await self._db.run_in_thread(self.run_retention_cleanup)
                    attempt = 0
                    self._last_worker_error = None
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._worker_restarts += 1
                    self._last_worker_error = f"{type(exc).__name__}: {exc}"
                    logger.exception(
                        "Telemetry worker iteration failed (restart #%d): %s",
                        self._worker_restarts,
                        self._last_worker_error,
                    )
                    delay = min(30.0, self._error_backoff_seconds * (2 ** min(attempt, 4)))
                    attempt += 1
                    await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise

    def get_soak_summary(self, *, limit: int = 30) -> SoakSummaryResponse:
        uptime_s = max(0.0, time.monotonic() - self._started_mono)
        uptime_h = uptime_s / 3600.0
        res = self.sample_process_resources()

        snapshots = list(self._snapshots)[:limit]
        total_snapshots = len(self._snapshots)
        if (
            self._db is not None
            and self._db.enabled
            and self._db.ensure_connected().connected
        ):
            try:
                with self._db.session() as session:
                    total_snapshots = int(
                        session.scalar(select(func.count(SoakHealthSnapshotRecord.id)))
                        or total_snapshots
                    )
            except Exception:
                pass

        latest = snapshots[0] if snapshots else self.capture_snapshot()
        restarts = self._worker_restarts
        if latest and isinstance(latest.worker_states, dict):
            wr = latest.worker_states.get("worker_restarts", {})
            if isinstance(wr, dict):
                restarts += sum(int(v) for v in wr.values())

        completed_72h = uptime_h >= 72.0
        note = (
            "72-hour continuous soak test completed."
            if completed_72h
            else f"Soak monitoring active ({uptime_h:.2f}h / 72.00h elapsed); 72h acceptance requires continuous uninterrupted operation."
        )

        return SoakSummaryResponse(
            started_at=self._started_at,
            uptime_seconds=round(uptime_s, 3),
            uptime_hours=round(uptime_h, 4),
            soak_72h_completed=completed_72h,
            status_note=note,
            current_rss_mb=res.rss_mb,
            peak_rss_mb=round(max(self._peak_rss_mb, res.rss_mb, res.rss_peak_mb or 0.0), 3),
            current_cpu_pct=res.cpu_pct,
            total_snapshots=total_snapshots,
            total_ws_reconnects=latest.ws_reconnects if latest else 0,
            total_db_failed_writes=latest.db_failed_writes if latest else 0,
            total_worker_restarts=restarts,
            last_retention_cleanup_at=self._last_cleanup_at,
            last_retention_result=self._last_cleanup_result,
            latest_snapshot=latest,
            recent_snapshots=snapshots,
        )
