"""ClockPort for deterministic time injection across domain, tests, and backtests."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol


class ClockPort(Protocol):
    def now_utc(self) -> datetime: ...

    def monotonic(self) -> float: ...
