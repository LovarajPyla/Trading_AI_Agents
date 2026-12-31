"""Verify hardened Kill Switch fail-closed semantics, split views, and Owner-only reset/close-all."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from trading_firm.agents.firm import TradingFirm
from trading_firm.domain.auth import AuthenticationError
from trading_firm.domain.kill_switch import KillSwitchTrippedError
from trading_firm.domain.order_gate import OrderRejectedError
from trading_firm.domain.types import (
    ActorRole,
    ApprovedOrder,
    OrderRequest,
    OrderSide,
    PermissionAction,
)
from trading_firm.models.schemas import OrderRequest as SchemaOrderRequest


def _signed(firm: TradingFirm, *, symbol: str = "RELIANCE", qty: int = 10, price: str = "2000.00", key: str = "k1") -> ApprovedOrder:
    now = firm.control_plane.clock.now_utc()
    px = Decimal(price)
    order = OrderRequest(
        order_id=f"ord_{key}",
        idempotency_key=key,
        symbol=symbol,
        side=OrderSide.BUY,
        quantity=qty,
        limit_price=px,
        last_price=px,
        reference_close=px,
        stop_loss_price=(px * Decimal("0.96")).quantize(Decimal("0.01")),
        data_timestamp=now,
    )
    assert firm.control_plane.owner_handle.approval_signer is not None
    return firm.control_plane.owner_handle.approval_signer.sign_approval(
        approval_id=f"apr_{key}",
        order=order,
        owner_id="owner_primary",
        approved_at=now,
        valid_from=now,
        expires_at=now + timedelta(minutes=15),
        mode=firm.control_plane.mode,
        account=firm.control_plane.account_id,
    )


def test_kill_switch_fail_closed_on_missing_or_corrupt_file(firm: TradingFirm) -> None:
    ks_file = firm.config.kill_switch_path
    ks_file.write_text("{corrupt json", encoding="utf-8")
    assert firm.kill_switch.is_armed() is True
    assert firm.kill_switch.get_state().source == "fail_closed"
    with pytest.raises(KillSwitchTrippedError):
        firm.kill_switch.ensure_disarmed("test")

    ks_file.unlink()
    assert firm.kill_switch.is_armed() is True
    assert firm.kill_switch.get_state().source == "fail_closed"


def test_trigger_blocks_orders_cancels_pending_and_does_not_sell_holdings(firm: TradingFirm) -> None:
    fill = firm.order_gate.execute(_signed(firm, qty=10, price="2000.00", key="buy1"))
    assert fill.quantity == 10

    pending = firm.approvals.enqueue(
        title="Pending buy",
        reason="test",
        order=SchemaOrderRequest(
            idempotency_key="pend1",
            symbol="RELIANCE",
            side="BUY",
            quantity=5,
            limit_price=2000.0,
            last_price=2000.0,
            data_timestamp=firm.control_plane.clock.now_utc(),
        ),
    )
    assert pending.status == "PENDING"

    # CEO triggers kill switch via split trigger view
    firm.ceo.trigger_emergency_stop("Anomaly detected")
    state = firm.kill_switch.get_state()
    assert state.armed is True
    assert state.cancelled_pending_orders == 1

    # Pending order is now BLOCKED
    item = firm.approvals.get(pending.approval_id)
    assert item is not None and item.status == "BLOCKED"

    # Existing holding is NOT sold automatically
    snap = firm.order_gate.get_snapshot()
    assert any(p.symbol == "RELIANCE" and p.quantity == 10 for p in snap.positions)

    # New orders are blocked
    with pytest.raises(OrderRejectedError, match="Kill switch"):
        firm.order_gate.execute(_signed(firm, key="buy2"))

    # CEO has NO reset attribute and cannot reset via Owner handle
    assert not hasattr(firm.kill_switch, "reset")
    assert not hasattr(firm.ceo, "reset_kill_switch")
    ceo_tok = firm.control_plane.token_service.issue(
        actor_id="ceo_test",
        role=ActorRole.CEO,
        issued_at=firm.control_plane.clock.now_utc(),
        ttl=timedelta(hours=1),
        scopes=frozenset({PermissionAction.TRIGGER_KILL_SWITCH}),
        nonce="ceo-reset-try",
    )
    with pytest.raises(AuthenticationError):
        firm._owner_handle.kill_switch_reset.reset(ceo_tok, "unauthorized")

    # Owner resets kill switch
    firm.owner_reset_kill_switch("Verified safe")
    assert firm.kill_switch.is_armed() is False


def test_close_all_requires_owner_and_exact_confirmation(firm: TradingFirm) -> None:
    firm.order_gate.execute(_signed(firm, qty=5, price="2000.00", key="buy_ca"))
    ceo_tok = firm.control_plane.token_service.issue(
        actor_id="ceo_test",
        role=ActorRole.CEO,
        issued_at=firm.control_plane.clock.now_utc(),
        ttl=timedelta(hours=1),
        scopes=frozenset({PermissionAction.TRIGGER_KILL_SWITCH}),
        nonce="ceo-close-try",
    )
    with pytest.raises(AuthenticationError):
        firm.order_gate.close_all_positions(ceo_tok, "CONFIRM CLOSE ALL")
    with pytest.raises(ValueError, match="CONFIRM CLOSE ALL"):
        firm.owner_close_all_positions("yes please")
    fills = firm.owner_close_all_positions("CONFIRM CLOSE ALL")
    assert len(fills) == 1
    assert firm.order_gate.get_snapshot().positions == ()


def test_auto_trip_on_repeated_errors(firm: TradingFirm) -> None:
    assert firm.kill_switch.is_armed() is False
    firm._kill_switch_trigger.record_execution_error("timeout 1")
    firm._kill_switch_trigger.record_execution_error("timeout 2")
    assert firm.kill_switch.is_armed() is False
    firm._kill_switch_trigger.record_execution_error("timeout 3")
    assert firm.kill_switch.is_armed() is True
    assert firm.kill_switch.get_state().source == "auto_risk"
