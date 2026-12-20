"""Tiny per-key log rate limiter (Task 27A) to stop outage log floods.

``allow(key)`` returns ``(emit, suppressed)``: the first call per key emits
immediately; later calls within ``interval_seconds`` are counted and suppressed;
the next emitted record reports how many were suppressed.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable


class LogThrottle:
    def __init__(self, interval_seconds: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.interval = interval_seconds
        self._clock = clock
        self._last: dict[str, float] = {}
        self._suppressed: dict[str, int] = {}
        self._lock = threading.Lock()  # callers include worker threads

    def allow(self, key: str) -> tuple[bool, int]:
        with self._lock:
            now = self._clock()
            last = self._last.get(key)
            if last is None or (now - last) >= self.interval:
                self._last[key] = now
                return True, self._suppressed.pop(key, 0)
            self._suppressed[key] = self._suppressed.get(key, 0) + 1
            return False, 0

    def reset(self, key: str) -> None:
        with self._lock:
            self._last.pop(key, None)
            self._suppressed.pop(key, None)
