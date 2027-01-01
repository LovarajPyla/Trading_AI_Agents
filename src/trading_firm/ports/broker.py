"""Decimal-exact BrokerPort interface substitutable across paper and live brokers."""

from __future__ import annotations

from decimal import Decimal
from typing import Protocol

from trading_firm.domain.types import (
    BrokerOrderLookupResult,
    Fill,
    OrderRequest,
    PortfolioSnapshot,
)


class BrokerPort(Protocol):
    def place_order(self, order: OrderRequest) -> Fill: ...

    def cancel_all_open(self) -> int: ...

    def get_snapshot(
        self, latest_prices: dict[str, Decimal] | None = None
    ) -> PortfolioSnapshot: ...

    def get_fills(self, limit: int = 100) -> list[Fill]: ...

    def get_order_status(self, order_id: str) -> BrokerOrderLookupResult: ...
