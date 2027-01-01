"""Pure stdlib point-in-time AI veto provider eliminating look-ahead bias (B2).

Zero third-party imports, zero I/O, zero wall-clock calls.
At rebalance date ``d``, an announcement published on ``published_at`` may veto
its symbol ONLY when ``published_at + lag_days <= d <= published_at + lag_days + expiry_days``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Protocol


@dataclass(frozen=True)
class VetoEvent:
    """Single dated adverse-event veto published on ``published_at``."""

    symbol: str
    published_at: date
    reason: str = "adverse_sentiment_veto"


class VetoProvider(Protocol):
    """Returns the set of symbols actively vetoed as of rebalance date ``as_of``."""

    def active_vetoes_on(self, as_of: date) -> frozenset[str]: ...


class PointInTimeVetoProvider:
    """Date-aware veto lookup enforcing publication lag and finite expiry."""

    def __init__(
        self,
        events: Iterable[VetoEvent],
        *,
        lag_days: int = 1,
        expiry_days: int = 30,
    ) -> None:
        if lag_days < 0:
            raise ValueError("lag_days must be non-negative")
        if expiry_days < 0:
            raise ValueError("expiry_days must be non-negative")
        self._events: tuple[VetoEvent, ...] = tuple(events)
        self._lag_days = lag_days
        self._expiry_days = expiry_days

    @property
    def events(self) -> tuple[VetoEvent, ...]:
        return self._events

    @property
    def lag_days(self) -> int:
        return self._lag_days

    @property
    def expiry_days(self) -> int:
        return self._expiry_days

    def active_vetoes_on(self, as_of: date) -> frozenset[str]:
        active: set[str] = set()
        lag = timedelta(days=self._lag_days)
        window = timedelta(days=self._expiry_days)
        for ev in self._events:
            effective_from = ev.published_at + lag
            effective_until = effective_from + window
            if effective_from <= as_of <= effective_until:
                active.add(ev.symbol)
        return frozenset(active)


EMPTY_VETO_PROVIDER: VetoProvider = PointInTimeVetoProvider((), lag_days=0, expiry_days=0)
