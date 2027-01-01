"""Reusable BrokerPort status & eventual-consistency contract tests (Slice 6d Safeguard 3).

Any future live broker adapter MUST pass this contract suite before live execution is enabled.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from trading_firm.adapters.broker_paper_decimal import DecimalPaperBroker
from trading_firm.adapters.clock import FixedClock
from trading_firm.adapters.idempotency_sqlite import SqliteIdempotencyStore
from trading_firm.config import load_config
from trading_firm.domain.order_gate import OrderGate
from trading_firm.domain.types import (
    BrokerOrderLookupResult,
    BrokerOrderStatus,
    Fill,
    OrderRequest,
    OrderSide,
    PortfolioSnapshot,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)


class EventuallyConsistentFakeBroker:
    """Simulates a live broker with read-replica lag, WORKING orders, and transient outages."""

    def __init__(self, clock: FixedClock) -> None:
        self._clock = clock
        self._orders: dict[str, Fill] = {}
        self._status_script: dict[str, list[BrokerOrderLookupResult]] = {}

    def script_statuses(self, order_id: str, sequence: list[BrokerOrderLookupResult]) -> None:
        self._status_script[order_id] = list(sequence)

    def place_order_accept_and_drop(self, order: OrderRequest) -> None:
        """Accept & fill remotely, simulating a dropped network response before local persist."""
        fill = Fill(
            fill_id=f"fill_{order.order_id}",
            order_id=order.order_id,
            symbol=order.symbol,
            side=order.side,
            quantity=order.quantity,
            requested_price=order.limit_price,
            fill_price=order.limit_price,
            notional_inr=order.limit_price * Decimal(order.quantity),
            total_charges_inr=Decimal("0"),
            slippage_bps=Decimal("0"),
            filled_at=self._clock.now_utc(),
        )
        self._orders[order.order_id] = fill

    def place_order(self, order: OrderRequest) -> Fill:
        self.place_order_accept_and_drop(order)
        raise TimeoutError("simulated post-accept network drop")

    def get_snapshot(self, latest_prices: dict[str, Decimal] | None = None) -> PortfolioSnapshot:
        return PortfolioSnapshot(
            as_of=self._clock.now_utc(),
            cash_inr=Decimal("1000000"),
            holdings_value_inr=Decimal("0"),
            equity_inr=Decimal("1000000"),
            peak_equity_inr=Decimal("1000000"),
            day_start_equity_inr=Decimal("1000000"),
            daily_pnl_pct=Decimal("0"),
            drawdown_from_peak_pct=Decimal("0"),
            gross_exposure_pct=Decimal("0"),
            positions=(),
        )

    def get_fills(self, limit: int = 100) -> list[Fill]:
        return list(self._orders.values())[-limit:]

    def get_order_status(self, order_id: str) -> BrokerOrderLookupResult:
        if order_id in self._status_script and self._status_script[order_id]:
            return self._status_script[order_id].pop(0)
        fill = self._orders.get(order_id)
        if fill is None:
            return BrokerOrderLookupResult(order_id, BrokerOrderStatus.NOT_FOUND, reason="not_visible")
        return BrokerOrderLookupResult(order_id, BrokerOrderStatus.FILLED, fill=fill, reason="filled")


def _build_gate(tmp_path: Path, broker: object, clk: FixedClock, name: str = "contract") -> tuple[OrderGate, SqliteIdempotencyStore, Any, str]:
    from trading_firm.bootstrap import build_control_plane

    cfg = load_config(PROJECT_ROOT)
    db = tmp_path / f"{name}.db"
    cfg.firm.db_path = str(db)
    cfg.firm.kill_switch_file = str(tmp_path / f"{name}.ks")
    cfg.firm.audit_anchor_file = str(tmp_path / f"{name}.anc")
    cfg.firm.allow_dev_self_sign = True
    cfg.risk_limits.enforce_market_hours = False
    cp = build_control_plane(cfg, clock=clk, known_symbols=frozenset({"ABC"}))
    cp.owner_handle.kill_switch_reset.reset(cp.owner_handle.actor, note="init")
    cp.reconciliation.set_expected_positions({})
    cp.order_gate._broker = broker  # type: ignore[assignment]
    cp.order_gate.reconcile()
    assert cp.owner_handle.approval_signer is not None
    return cp.order_gate, cp.idempotency, cp.owner_handle.approval_signer, cp.owner_handle.actor.identity.actor_id


def test_paper_broker_satisfies_lookup_contract(tmp_path: Path) -> None:
    cfg = load_config(PROJECT_ROOT)
    clk = FixedClock(T0)
    broker = DecimalPaperBroker(
        db_path=tmp_path / "pb.db",
        initial_capital_inr=Decimal("100000"),
        cost_schedules=cfg.to_domain_cost_schedules(),
        clock=clk,
    )
    # Unknown order returns NOT_FOUND
    missing = broker.get_order_status("never_sent")
    assert missing.status == BrokerOrderStatus.NOT_FOUND
    assert missing.fill is None

    # Placed order returns FILLED with matching order_id
    o = OrderRequest("pb_1", "k_pb_1", "ABC", OrderSide.BUY, 1, Decimal("100"), Decimal("100"), T0)
    placed = broker.place_order(o)
    found = broker.get_order_status("pb_1")
    assert found.status == BrokerOrderStatus.FILLED
    assert found.fill is not None and found.fill.fill_id == placed.fill_id


def test_eventually_consistent_broker_stays_unknown_until_terminal_fill(tmp_path: Path) -> None:
    clk = FixedClock(T0)
    broker = EventuallyConsistentFakeBroker(clk)
    gate, idem, signer, owner_id = _build_gate(tmp_path, broker, clk)

    o = OrderRequest("ec_1", "k_ec_1", "ABC", OrderSide.BUY, 1, Decimal("100"), Decimal("100"), T0)
    apr = signer.sign_approval(
        approval_id="apr_ec_1",
        order=o,
        owner_id=owner_id,
        approved_at=T0,
        valid_from=T0,
        expires_at=T0 + timedelta(hours=1),
        mode="paper",
        account="paper_default",
    )
    # Simulate remote acceptance followed by network timeout before local fill persistence
    with pytest.raises(TimeoutError, match="post-accept network drop"):
        gate.execute(apr)
    assert idem.list_unresolved() == [("k_ec_1", "ec_1", "UNKNOWN_EXECUTION")]

    # Script realistic eventual-consistency progression:
    # 1. NOT_FOUND (read replica lag) -> MUST stay UNKNOWN_EXECUTION
    # 2. WORKING (accepted at exchange, pending fill) -> MUST stay UNKNOWN_EXECUTION
    # 3. UNAVAILABLE (broker lookup outage) -> MUST stay UNKNOWN_EXECUTION
    # 4. (script exhausted) -> actual remote fill visible -> transitions to EXECUTED!
    broker.script_statuses(
        "ec_1",
        [
            BrokerOrderLookupResult("ec_1", BrokerOrderStatus.NOT_FOUND, reason="replica_lag"),
            BrokerOrderLookupResult("ec_1", BrokerOrderStatus.WORKING, reason="open_at_exchange"),
            BrokerOrderLookupResult("ec_1", BrokerOrderStatus.UNAVAILABLE, reason="http_503"),
        ],
    )
    for expected in ("UNKNOWN_EXECUTION", "UNKNOWN_EXECUTION", "UNKNOWN_EXECUTION"):
        assert dict(gate.resolve_unresolved_orders())["k_ec_1"] == expected
        assert idem.exists("k_ec_1") is True

    # Restart simulation: fresh SqliteIdempotencyStore & OrderGate pointing at same DB recover FILLED
    gate_restarted, idem_restarted, _, _ = _build_gate(tmp_path, broker, clk)
    assert dict(gate_restarted.resolve_unresolved_orders())["k_ec_1"] == "EXECUTED"
    assert idem_restarted.list_unresolved() == []
    rec = idem_restarted.get_record("k_ec_1")
    assert rec is not None and rec["status"] == "EXECUTED" and rec["broker_status"] == "FILLED"
