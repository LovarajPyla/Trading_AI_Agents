"""Verify every deterministic risk rule inside OrderGate."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from trading_firm.agents.firm import TradingFirm
from trading_firm.control.order_gate import OrderRejectedError
from trading_firm.models.schemas import InstrumentType, OrderRequest, OrderSide


def _order(**overrides) -> OrderRequest:
    defaults = dict(
        idempotency_key="ord_ok_1",
        symbol="RELIANCE",
        side=OrderSide.BUY,
        quantity=10,
        limit_price=2000.0,
        last_price=2000.0,
        stop_loss_price=1900.0,  # Rs 100 risk * 10 = Rs 1,000 = 0.1% of Rs 10L
        data_timestamp=datetime.now(timezone.utc),
    )
    defaults.update(overrides)
    return OrderRequest(**defaults)


def test_rejects_unapproved_order(firm: TradingFirm) -> None:
    res = firm.order_gate.validate(_order(), owner_approved=False)
    assert res.allowed is False
    assert res.checks["owner_approved"] is False


def test_rejects_fno_and_unknown_symbol_and_price_deviation(firm: TradingFirm) -> None:
    r_fno = firm.order_gate.validate(_order(instrument_type=InstrumentType.FUTURES), owner_approved=True)
    assert r_fno.allowed is False and r_fno.checks["instrument_allowed"] is False

    r_sym = firm.order_gate.validate(_order(symbol="FAKECO"), owner_approved=True)
    assert r_sym.allowed is False and r_sym.checks["known_symbol"] is False

    r_px = firm.order_gate.validate(_order(limit_price=2200.0, last_price=2000.0), owner_approved=True)
    assert r_px.allowed is False and r_px.checks["price_sanity"] is False


def test_rejects_position_cap_and_risk_per_trade(firm: TradingFirm) -> None:
    # 60 * 2000 = 120,000 = 12% > 10% cap
    r_pos = firm.order_gate.validate(_order(quantity=60, stop_loss_price=1980.0), owner_approved=True)
    assert r_pos.allowed is False and r_pos.checks["position_cap_ok"] is False

    # 30 * (2000 - 1700) = 9,000 = 0.9% > 0.5% risk per trade cap
    r_risk = firm.order_gate.validate(_order(quantity=30, stop_loss_price=1700.0), owner_approved=True)
    assert r_risk.allowed is False and r_risk.checks["risk_per_trade_ok"] is False


def test_rejects_stale_data_and_auto_trips_kill_switch(firm: TradingFirm) -> None:
    old_ts = datetime.now(timezone.utc) - timedelta(days=3)
    res = firm.order_gate.validate(_order(data_timestamp=old_ts), owner_approved=True)
    assert res.allowed is False and res.checks["fresh_data"] is False
    assert firm.kill_switch.is_armed() is True


def test_rejects_daily_loss_breach_and_peak_drawdown(firm: TradingFirm) -> None:
    # Simulate -3% daily loss
    firm._paper_broker_for_tests.set_account_state_for_test(cash_inr=970_000.0, day_start_equity_inr=1_000_000.0, peak_equity_inr=1_000_000.0)
    res = firm.order_gate.validate(_order(), owner_approved=True)
    assert res.allowed is False and res.checks["daily_loss_ok"] is False
    assert firm.kill_switch.is_armed() is True

    # Reset & test 12% peak drawdown
    firm.owner_reset_kill_switch()
    firm._paper_broker_for_tests.set_account_state_for_test(cash_inr=880_000.0, day_start_equity_inr=880_000.0, peak_equity_inr=1_000_000.0)
    res2 = firm.order_gate.validate(_order(idempotency_key="ord_dd"), owner_approved=True)
    assert res2.allowed is False and res2.checks["drawdown_ok"] is False
    assert firm.kill_switch.is_armed() is True


def test_rejects_duplicate_and_short_sell(firm: TradingFirm) -> None:
    firm.order_gate.execute(_order(idempotency_key="dup_1"), owner_approved=True)
    with pytest.raises(OrderRejectedError, match="Duplicate"):
        firm.order_gate.execute(_order(idempotency_key="dup_1"), owner_approved=True)

    with pytest.raises(OrderRejectedError, match="short"):
        firm.order_gate.execute(
            _order(idempotency_key="short_1", symbol="TCS", side=OrderSide.SELL, quantity=5),
            owner_approved=True,
        )
