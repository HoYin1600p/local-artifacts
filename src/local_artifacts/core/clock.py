"""Injectable monotonic/wall clock helpers for deterministic lease and retry logic."""

from __future__ import annotations

import threading
import time
from typing import Protocol


class Clock(Protocol):
    """Wall-clock time provider returning integer epoch milliseconds."""

    def now_ms(self) -> int:
        """Return the current UTC Unix timestamp in milliseconds."""
        ...


class SystemClock:
    """Production clock backed by ``time.time()``."""

    def now_ms(self) -> int:
        return int(time.time() * 1000)


class FakeClock:
    """Thread-safe manually advancing clock for unit and integration tests."""

    def __init__(self, initial_ms: int = 1_700_000_000_000) -> None:
        self._now_ms = int(initial_ms)
        self._lock = threading.Lock()

    def now_ms(self) -> int:
        with self._lock:
            return self._now_ms

    def advance_ms(self, delta_ms: int) -> int:
        with self._lock:
            if delta_ms < 0:
                raise ValueError("delta_ms must be non-negative")
            self._now_ms += int(delta_ms)
            return self._now_ms

    def set_ms(self, value_ms: int) -> int:
        with self._lock:
            self._now_ms = int(value_ms)
            return self._now_ms
