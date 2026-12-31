"""Pre-trade broker reconciliation port."""

from __future__ import annotations

from typing import Protocol

from trading_firm.domain.types import ReconciliationStatus


class ReconciliationPort(Protocol):
    def latest_status(self) -> ReconciliationStatus | None: ...

    def reconcile_now(self, actual_positions: dict[str, int]) -> ReconciliationStatus: ...
