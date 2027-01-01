"""Ports for multi-market profiles, price history, corporate actions, constituents, and snapshots."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Protocol

from trading_firm.domain.market_data import (
    ConstituentInterval,
    CorporateAction,
    DataProvenance,
    OhlcvBar,
)
from trading_firm.domain.market_profile import MarketProfile


class PriceHistoryPort(Protocol):
    """Fetches EOD OHLCV bars together with immutable DataProvenance."""

    def fetch_eod_bars(
        self,
        *,
        start_date: date,
        end_date: date,
        symbols: Sequence[str] | None = None,
    ) -> tuple[list[OhlcvBar], DataProvenance]: ...


class CorporateActionsPort(Protocol):
    """Provides splits, bonuses, dividends, mergers, demergers, and symbol changes."""

    def fetch_actions(
        self, *, start_date: date, end_date: date
    ) -> list[CorporateAction]: ...


class IndexConstituentsPort(Protocol):
    """Provides point-in-time index membership intervals from reconstitution announcements."""

    def get_constituent_intervals(self, index_id: str) -> list[ConstituentInterval]: ...


class MarketProfilePort(Protocol):
    """Loads MarketProfile configuration by market identifier."""

    def get_profile(self, market_id: str) -> MarketProfile: ...
