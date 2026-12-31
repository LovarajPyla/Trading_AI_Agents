"""Exchange trading calendar port (multi-market safe, timezone-aware)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Protocol


class MarketCalendarPort(Protocol):
    """Provides session schedule, holiday checks, coverage verification, and EOD freshness dates."""

    @property
    def market_id(self) -> str: ...

    def covers_range(self, start: date, end: date) -> bool: ...

    def is_trading_day(self, day: date) -> bool: ...

    def session_close_utc(self, day: date) -> datetime: ...

    def most_recent_completed_session(self, now_utc: datetime) -> date: ...

    def is_market_open(self, now_utc: datetime) -> bool: ...

    def next_session_open(self, now_utc: datetime) -> datetime: ...
