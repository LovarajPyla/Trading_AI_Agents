"""Verify Kill Switch fail-closed semantics, pending cancellation, Owner-only reset, and separate close-all."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from trading_firm.agents.firm import TradingFirm
from trading_firm.control.kill_switch import KillSwitchTrippedError
from trading_firm.control.order_gate import OrderRejectedError
from trading_firm.models.permissions import PermissionDeniedError
from trading_firm.models.schemas import ActorType, OrderRequest, OrderSide


def _sample_order(symbol: str = "RELIANCE", qty: int = 10, price: float = 2000.0, key: str = "k1") -> OrderRequest:
    return OrderRequest(
        idempotency_key=key,
        symbol=symbol,
        side=OrderSide.BUY,
        quantity=qty,
        limit_price=price,
        last_price=price,
        stop_loss_price=price * 0.96,
        data_timestamp=datetime.now(timezone.utc),
    )


def test_kill_switch_fail_closed_on_missing_or_corrupt_file(firm: TradingFirm) -> None:
    ks_file = firm.kill_switch.state_path
    ks_file.write_text("{corrupt json", encoding="utf-8")
    assert firm.kill_switch.is_armed() is True
    assert firm.kill_switch.get_state().source == "fail_closed"
    with pytest.raises(KillSwitchTrippedError):
        firm.kill_switch.ensure_disarmed("test")

    ks_file.unlink()
    assert firm.kill_switch.is_armed() is True
    assert firm.kill_switch.get_state().source == "fail_closed"


def test_trigger_blocks_orders_cancels_pending_and_does_not_sell_holdings(firm: TradingFirm) -> None:
    # Execute one valid buy first so we have an open holding
    fill = firm.order_gate.execute(_sample_order(qty=10, price=2000.0, key="buy1"), owner_approved=True)
    assert fill.quantity == 10

    # Enqueue a pending approval
    pending = firm.approvals.enqueue(title="Pending buy", reason="test", order=_sample_order(key="pend1"))
    assert pending.status == "PENDING"

    # CEO triggers kill switch
    state = firm.kill_switch.trigger(ActorType.CEO, "Anomaly detected", source="ceo")
    assert state.armed is True
    assert state.cancelled_pending_orders == 1

    # Pending order is now BLOCKED
    assert firm.approvals.get(pending.approval_id).status == "BLOCKED"

    # Existing holding is NOT sold automatically
    snap = firm.order_gate.get_portfolio_snapshot()
    assert any(p.symbol == "RELIANCE" and p.quantity == 10 for p in snap.positions)

    # New orders are blocked
    with pytest.raises(OrderRejectedError, match="Kill switch is ARMED"):
        firm.order_gate.execute(_sample_order(key="buy2"), owner_approved=True)

    # CEO cannot reset kill switch — ONLY Owner can
    with pytest.raises(PermissionDeniedError):
        firm.kill_switch.reset(ActorType.CEO)

    # Owner resets kill switch
    firm.owner_reset_kill_switch("Verified safe")
    assert firm.kill_switch.is_armed() is False


def test_close_all_requires_owner_and_exact_confirmation(firm: TradingFirm) -> None:
    firm.order_gate.execute(_sample_order(qty=5, price=2000.0, key="buy_ca"), owner_approved=True)
    with pytest.raises(PermissionDeniedError):
        firm.order_gate.close_all_positions(ActorType.CEO, "CONFIRM CLOSE ALL")
    with pytest.raises(ValueError, match="CONFIRM CLOSE ALL"):
        firm.owner_close_all_positions("yes please")
    fills = firm.owner_close_all_positions("CONFIRM CLOSE ALL")
    assert len(fills) == 1
    assert firm.order_gate.get_portfolio_snapshot().positions == []


def test_auto_trip_on_repeated_errors(firm: TradingFirm) -> None:
    assert firm.kill_switch.is_armed() is False
    firm.kill_switch.record_execution_error("timeout 1", threshold=3)
    firm.kill_switch.record_execution_error("timeout 2", threshold=3)
    assert firm.kill_switch.is_armed() is False
    firm.kill_switch.record_execution_error("timeout 3", threshold=3)
    assert firm.kill_switch.is_armed() is True
    assert firm.kill_switch.get_state().source == "auto_risk"
