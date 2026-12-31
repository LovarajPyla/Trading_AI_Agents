"""Abstract broker adapter protocol."""

from __future__ import annotations

from typing import Protocol

from trading_firm.models.schemas import FillReport, OrderRequest, PortfolioSnapshot


class BrokerAdapter(Protocol):
    def place_order(self, order: OrderRequest) -> FillReport:
        ...

    def get_portfolio_snapshot(self, latest_prices: dict[str, float] | None = None) -> PortfolioSnapshot:
        ...

    def get_fills(self, limit: int = 100) -> list[FillReport]:
        ...
