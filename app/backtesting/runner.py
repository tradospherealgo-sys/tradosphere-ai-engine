"""Run CPU-bound backtests off the API event loop.

``run_backtest`` is pure-Python and CPU-heavy. Running it inline on the event loop
freezes WebSocket heartbeats, the strategy monitor and every API call until it
finishes. This module runs it in a single, lazily started worker process (default)
or a worker thread, one backtest at a time, so a laptop never runs more than one.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Executor, ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
import logging
import threading
from typing import Any, Literal

from app.backtesting.engine import run_backtest
from app.backtesting.schemas import BacktestConfig
from app.backtesting.validation import run_train_test_backtest

logger = logging.getLogger(__name__)

ExecutorKind = Literal["process", "thread"]


def _execute(dataset: Any, config: BacktestConfig, train_ratio: float | None) -> tuple[Any, Any]:
    """Top-level (picklable) worker entry point. Returns (result, train_test_or_None)."""
    if train_ratio is not None:
        tt = run_train_test_backtest(dataset, config=config, train_ratio=train_ratio)
        return tt.out_of_sample, tt
    return run_backtest(dataset, config=config), None


class BacktestRunner:
    """Serialises backtests onto one off-loop worker."""

    def __init__(self, *, kind: ExecutorKind = "process") -> None:
        self.kind = kind
        self._executor: Executor | None = None
        self._lock = threading.Lock()
        self._slot = threading.Semaphore(1)
        self.completed_total = 0
        self.failed_total = 0
        self.worker_restarts_total = 0

    def _get_executor(self) -> Executor:
        with self._lock:
            if self._executor is None:
                self._executor = (
                    ProcessPoolExecutor(max_workers=1)
                    if self.kind == "process"
                    else ThreadPoolExecutor(max_workers=1, thread_name_prefix="backtest")
                )
            return self._executor

    def _discard_executor(self) -> None:
        with self._lock:
            executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    @property
    def busy(self) -> bool:
        acquired = self._slot.acquire(blocking=False)
        if acquired:
            self._slot.release()
        return not acquired

    async def run(
        self, dataset: Any, config: BacktestConfig, *, train_ratio: float | None = None
    ) -> tuple[Any, Any]:
        """Run one backtest off the event loop; at most one runs at a time."""
        await asyncio.to_thread(self._slot.acquire)
        try:
            loop = asyncio.get_running_loop()
            try:
                result = await loop.run_in_executor(
                    self._get_executor(), _execute, dataset, config, train_ratio
                )
            except BrokenProcessPool as exc:
                # The worker died (OOM, crash). Replace it so the next run works.
                self.failed_total += 1
                self.worker_restarts_total += 1
                self._discard_executor()
                logger.error("Backtest worker process died; it will be restarted on next run")
                raise RuntimeError("Backtest worker process crashed") from exc
            except Exception:
                self.failed_total += 1
                raise
            self.completed_total += 1
            return result
        finally:
            self._slot.release()

    def shutdown(self) -> None:
        self._discard_executor()
