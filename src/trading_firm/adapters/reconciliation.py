"""ReconciliationPort adapter tracking expected positions and last verification time."""

from __future__ import annotations

import threading

from trading_firm.domain.types import ReconciliationStatus
from trading_firm.ports.clock import ClockPort


class LedgerReconciliationAdapter:
    def __init__(
        self,
        clock: ClockPort,
        expected_positions: dict[str, int] | None = None,
    ) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._expected: dict[str, int] = dict(expected_positions or {})
        self._latest: ReconciliationStatus | None = None

    def set_expected_positions(self, expected: dict[str, int]) -> None:
        with self._lock:
            self._expected = {k: v for k, v in expected.items() if v != 0}

    def latest_status(self) -> ReconciliationStatus | None:
        with self._lock:
            return self._latest

    def reconcile_now(self, actual_positions: dict[str, int]) -> ReconciliationStatus:
        with self._lock:
            actual = {k: v for k, v in actual_positions.items() if v != 0}
            mismatches = tuple(
                f"{sym}: expected {self._expected.get(sym, 0)}, broker has {actual.get(sym, 0)}"
                for sym in sorted(set(actual) | set(self._expected))
                if actual.get(sym, 0) != self._expected.get(sym, 0)
            )
            status = ReconciliationStatus(
                checked_at=self._clock.now_utc(),
                matched=not mismatches,
                mismatches=mismatches,
            )
            self._latest = status
            return status

    def apply_corporate_action(self, action: object) -> bool:
        """Adjust expected position quantity (and symbol rename) after a verified corporate action."""
        from decimal import Decimal

        from trading_firm.domain.corporate_actions import (
            CorporateActionRecord,
            apply_action_to_position,
        )

        if not isinstance(action, CorporateActionRecord):
            raise TypeError("action must be a CorporateActionRecord")
        with self._lock:
            sym = action.symbol.upper()
            qty = self._expected.get(sym, 0)
            if qty == 0:
                return False
            adj = apply_action_to_position(
                symbol=sym, quantity=qty, avg_cost=Decimal("0"), action=action
            )
            if adj.new_symbol != sym:
                self._expected.pop(sym, None)
            if adj.quantity != 0:
                self._expected[adj.new_symbol] = adj.quantity
            else:
                self._expected.pop(adj.new_symbol, None)
            return adj.applied
