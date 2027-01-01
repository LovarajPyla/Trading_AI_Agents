"""Pure stdlib exchange trading calendar and EOD freshness checks (B1 fail-closed).

Zero third-party imports, zero I/O, zero wall-clock calls.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo


class CalendarCoverageError(RuntimeError):
    """Raised when the exchange calendar does not cover today through the required lookahead."""


class StaleMarketDataError(RuntimeError):
    """Raised when the latest market bar lags the most recent completed trading session."""


def _parse_hhmm(value: str) -> time:
    hh_s, mm_s = value.strip().split(":", 1)
    return time(int(hh_s), int(mm_s))


@dataclass(frozen=True)
class MarketCalendar:
    """Deterministic multi-market session calendar (holidays, early closes, coverage guard)."""

    market_id: str
    timezone_name: str
    regular_open: str
    regular_close: str
    coverage_start: date
    coverage_end: date
    holidays: frozenset[date] = field(default_factory=frozenset)
    early_closes: dict[date, str] = field(default_factory=dict)
    source_note: str = ""
    verify_before_live: bool = True

    def _tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)

    def covers_range(self, start: date, end: date) -> bool:
        return self.coverage_start <= start and end <= self.coverage_end

    def ensure_coverage(self, today: date, *, lookahead_days: int = 30) -> None:
        required_end = today + timedelta(days=lookahead_days)
        if not self.covers_range(today, required_end):
            raise CalendarCoverageError(
                f"Calendar '{self.market_id}' ({self.coverage_start}..{self.coverage_end}) "
                f"does not cover required window {today}..{required_end}"
            )

    def is_trading_day(self, day: date) -> bool:
        if day.weekday() >= 5:
            return False
        return day not in self.holidays

    def _close_time_local(self, day: date) -> time:
        override = self.early_closes.get(day)
        return _parse_hhmm(override if override is not None else self.regular_close)

    def _open_time_local(self) -> time:
        return _parse_hhmm(self.regular_open)

    def session_close_utc(self, day: date) -> datetime:
        local_dt = datetime.combine(day, self._close_time_local(day), tzinfo=self._tz())
        return local_dt.astimezone(UTC)

    def is_market_open(self, now_utc: datetime) -> bool:
        local_now = now_utc.astimezone(self._tz())
        day = local_now.date()
        if not self.is_trading_day(day):
            return False
        return self._open_time_local() <= local_now.time() < self._close_time_local(day)

    def most_recent_completed_session(self, now_utc: datetime) -> date:
        """Return the latest trading date whose session close has already passed at ``now_utc``."""
        local_now = now_utc.astimezone(self._tz())
        candidate = local_now.date()
        if self.is_trading_day(candidate) and local_now.time() >= self._close_time_local(candidate):
            return candidate
        candidate -= timedelta(days=1)
        while not self.is_trading_day(candidate):
            candidate -= timedelta(days=1)
        return candidate

    def previous_trading_day(self, day: date) -> date:
        """Return the immediately preceding trading session strictly before ``day``."""
        candidate = day - timedelta(days=1)
        while not self.is_trading_day(candidate):
            candidate -= timedelta(days=1)
        return candidate

    def next_session_open(self, now_utc: datetime) -> datetime:
        local_now = now_utc.astimezone(self._tz())
        candidate = local_now.date()
        open_t = self._open_time_local()
        if self.is_trading_day(candidate) and local_now.time() < open_t:
            return datetime.combine(candidate, open_t, tzinfo=self._tz()).astimezone(UTC)
        candidate += timedelta(days=1)
        while not self.is_trading_day(candidate):
            candidate += timedelta(days=1)
        return datetime.combine(candidate, open_t, tzinfo=self._tz()).astimezone(UTC)


def check_eod_freshness(
    *,
    latest_bar_date: date,
    now_utc: datetime,
    calendar: MarketCalendar,
    lookahead_days: int = 30,
) -> tuple[bool, str, date]:
    """Verify calendar coverage AND that ``latest_bar_date`` equals the last completed session."""
    today_local = now_utc.astimezone(ZoneInfo(calendar.timezone_name)).date()
    calendar.ensure_coverage(today_local, lookahead_days=lookahead_days)
    expected = calendar.most_recent_completed_session(now_utc)
    if latest_bar_date < expected:
        return (
            False,
            f"STALE_MARKET_DATA: latest bar is {latest_bar_date.isoformat()}, "
            f"expected most recent completed session {expected.isoformat()}",
            expected,
        )
    return True, "", expected
