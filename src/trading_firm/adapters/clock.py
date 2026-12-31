"""ClockPort implementations: SystemClock and deterministic FixedClock."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta


class SystemClock:
    def now_utc(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()


class FixedClock:
    """Deterministic controllable clock for unit tests, property tests, and backtests."""

    def __init__(self, initial_utc: datetime, initial_mono: float = 1000.0) -> None:
        if initial_utc.tzinfo is None:
            raise ValueError("initial_utc must be timezone-aware")
        self._now = initial_utc.astimezone(UTC)
        self._mono = float(initial_mono)
        self._lock = threading.Lock()

    def now_utc(self) -> datetime:
        with self._lock:
            return self._now

    def monotonic(self) -> float:
        with self._lock:
            return self._mono

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._now += timedelta(seconds=seconds)
            self._mono += seconds

    def set_now(self, new_utc: datetime) -> None:
        if new_utc.tzinfo is None:
            raise ValueError("new_utc must be timezone-aware")
        with self._lock:
            self._now = new_utc.astimezone(UTC)
