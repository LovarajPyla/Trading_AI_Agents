"""Verify deterministic risk rules on the hardened domain OrderGate wired into TradingFirm."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from trading_firm.agents.firm import TradingFirm
from trading_firm.domain.order_gate import OrderRejectedError
from trading_firm.domain.types import (
    ApprovedOrder,
    AutoTripRuleId,
    InstrumentType,
    OrderRequest,
    OrderSide,
)


def _signed(
    firm: TradingFirm,
    *,
    unsigned: bool = False,
    data_age: timedelta = timedelta(0),
    **overrides: object,
) -> ApprovedOrder:
    now = firm.control_plane.clock.now_utc()
    defaults: dict[str, object] = {
        "order_id": f"ord_{overrides.get('idempotency_key', 'ord_ok_1')}",
        "idempotency_key": "ord_ok_1",
        "symbol": "RELIANCE",
        "side": OrderSide.BUY,
        "quantity": 10,
        "limit_price": Decimal("2000.00"),
        "last_price": Decimal("2000.00"),
        "reference_close": Decimal("2000.00"),
        "stop_loss_price": Decimal("1900.00"),
        "data_timestamp": now - data_age,
        "instrument_type": InstrumentType.EQUITY_CASH,
    }
    defaults.update(overrides)
    order = OrderRequest(**defaults)  # type: ignore[arg-type]
    if unsigned:
        return ApprovedOrder(
            approval_id="unsigned",
            order=order,
            order_digest="",
            approved_by="",
            approved_at=now,
            expires_at=now + timedelta(minutes=15),
            owner_signature="",
            mode=firm.control_plane.mode,
            account=firm.control_plane.account_id,
            valid_from=now,
        )
    assert firm.control_plane.owner_handle.approval_signer is not None
    return firm.control_plane.owner_handle.approval_signer.sign_approval(
        approval_id=f"apr_{order.idempotency_key}",
        order=order,
        owner_id="owner_primary",
        approved_at=now,
        valid_from=now,
        expires_at=now + timedelta(minutes=15),
        mode=firm.control_plane.mode,
        account=firm.control_plane.account_id,
    )


def test_rejects_unapproved_order(firm: TradingFirm) -> None:
    res = firm.order_gate.validate(_signed(firm, unsigned=True))
    assert res.allowed is False
    assert res.checks[AutoTripRuleId.APPROVAL_INVALID.value] is False


def test_rejects_fno_and_unknown_symbol_and_price_deviation(firm: TradingFirm) -> None:
    r_fno = firm.order_gate.validate(_signed(firm, instrument_type=InstrumentType.FUTURES))
    assert r_fno.allowed is False and r_fno.checks[AutoTripRuleId.INSTRUMENT_BANNED.value] is False

    r_sym = firm.order_gate.validate(_signed(firm, symbol="FAKECO"))
    assert r_sym.allowed is False and r_sym.checks[AutoTripRuleId.UNKNOWN_SYMBOL.value] is False

    r_px = firm.order_gate.validate(_signed(firm, limit_price=Decimal("2200.00"), last_price=Decimal("2000.00")))
    assert r_px.allowed is False and r_px.checks[AutoTripRuleId.PRICE_DEVIATION.value] is False


def test_rejects_position_cap_and_risk_per_trade(firm: TradingFirm) -> None:
    # 60 * 2000 = 120,000 = 12% > 10% cap
    r_pos = firm.order_gate.validate(_signed(firm, quantity=60, stop_loss_price=Decimal("1980.00")))
    assert r_pos.allowed is False and r_pos.checks[AutoTripRuleId.POSITION_CAP.value] is False

    # 30 * (2000 - 1700) = 9,000 = 0.9% > 0.5% risk per trade cap
    r_risk = firm.order_gate.validate(_signed(firm, quantity=30, stop_loss_price=Decimal("1700.00")))
    assert r_risk.allowed is False and r_risk.checks[AutoTripRuleId.RISK_PER_TRADE.value] is False


def test_rejects_stale_data_and_auto_trips_kill_switch(firm: TradingFirm) -> None:
    with pytest.raises(OrderRejectedError) as exc_info:
        firm.order_gate.execute(_signed(firm, data_age=timedelta(days=3)))
    assert exc_info.value.result.checks[AutoTripRuleId.STALE_MARKET_DATA.value] is False
    assert firm.kill_switch.is_armed() is True


def test_rejects_duplicate_and_short_sell(firm: TradingFirm) -> None:
    firm.order_gate.execute(_signed(firm, idempotency_key="dup_1"))
    with pytest.raises(OrderRejectedError):
        firm.order_gate.execute(_signed(firm, idempotency_key="dup_1"))

    with pytest.raises(OrderRejectedError, match="only 0 held"):
        firm.order_gate.execute(
            _signed(firm, idempotency_key="short_1", symbol="TCS", side=OrderSide.SELL, quantity=5)
        )
