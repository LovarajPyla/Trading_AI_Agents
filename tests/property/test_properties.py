"""Hypothesis property-based tests for cost math, risk checks, signatures, and dated schedules."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from trading_firm.adapters.audit_anchor_file import AppendOnlyFileAnchor
from trading_firm.adapters.audit_sqlite import SqliteAuditLog
from trading_firm.adapters.clock import FixedClock
from trading_firm.config import load_config
from trading_firm.domain.auth import ApprovalSigner
from trading_firm.domain.costs import compute_india_equity_costs_decimal, resolve_cost_schedule
from trading_firm.domain.risk_checks import (
    OrderCheckContext,
    check_max_order_value,
    check_no_short_sell,
    check_position_cap,
    check_price_band,
)
from trading_firm.domain.types import (
    ActorRole,
    DomainEvent,
    KillSwitchState,
    OrderRequest,
    OrderSide,
    PortfolioSnapshot,
    Position,
    ReconciliationStatus,
    RiskLimits,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_SCHEDULES = load_config(PROJECT_ROOT).to_domain_cost_schedules()
_NOW = datetime(2026, 6, 11, 5, 0, tzinfo=UTC)


@given(
    notional=st.decimals(min_value="0.00", max_value="50000000.00", places=2, allow_nan=False, allow_infinity=False),
    side=st.sampled_from([OrderSide.BUY, OrderSide.SELL]),
)
@settings(max_examples=80)
def test_cost_invariants_exact_decimal(notional: Decimal, side: OrderSide) -> None:
    sched = _SCHEDULES[-1]
    bd = compute_india_equity_costs_decimal(notional, side, sched)
    assert bd.total_charges >= Decimal("0")
    assert bd.total_all_in >= bd.total_charges
    assert bd.stt >= Decimal("0")
    if side == OrderSide.SELL:
        assert bd.stamp_duty == Decimal("0")
    elif notional > Decimal("10.00"):
        assert bd.stamp_duty > Decimal("0")


@given(
    n1=st.decimals(min_value="100.00", max_value="1000000.00", places=2, allow_nan=False, allow_infinity=False),
    delta=st.decimals(min_value="0.00", max_value="1000000.00", places=2, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=60)
def test_cost_monotonic_in_notional(n1: Decimal, delta: Decimal) -> None:
    sched = _SCHEDULES[-1]
    b1 = compute_india_equity_costs_decimal(n1, OrderSide.BUY, sched)
    b2 = compute_india_equity_costs_decimal(n1 + delta, OrderSide.BUY, sched)
    assert b2.total_all_in >= b1.total_all_in


@given(
    qty=st.integers(min_value=1, max_value=5000),
    price=st.decimals(min_value="10.00", max_value="50000.00", places=2, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=80)
def test_risk_check_order_value_and_position_cap_invariants(qty: int, price: Decimal) -> None:
    limits = RiskLimits(max_order_value_inr=Decimal("200000.00"), max_position_pct=Decimal("10.0"))
    snap = PortfolioSnapshot(
        as_of=_NOW,
        cash_inr=Decimal("1000000.00"),
        holdings_value_inr=Decimal("0.00"),
        equity_inr=Decimal("1000000.00"),
        peak_equity_inr=Decimal("1000000.00"),
        day_start_equity_inr=Decimal("1000000.00"),
        daily_pnl_pct=Decimal("0"),
        drawdown_from_peak_pct=Decimal("0"),
        gross_exposure_pct=Decimal("0"),
        positions=(),
    )
    order = OrderRequest("o", "i", "RELIANCE", OrderSide.BUY, qty, price, price, _NOW, reference_close=price)
    ctx = OrderCheckContext(
        order=order, approved=None, approval_valid=False, approval_error="", approval_already_used=False,
        kill_switch_state=KillSwitchState(armed=False), limits=limits,
        known_symbols=frozenset({"RELIANCE"}), snapshot=snap, now_utc=_NOW,
        is_duplicate_key=False, recent_ops_count=0, daily_order_count=0,
        reconciliation=ReconciliationStatus(_NOW, True),
    )
    notional = Decimal(qty) * price
    assert check_max_order_value(ctx).passed == (notional <= limits.max_order_value_inr)
    assert check_position_cap(ctx).passed == ((notional / snap.equity_inr) * Decimal("100") <= limits.max_position_pct)


@given(
    ref=st.decimals(min_value="10.00", max_value="10000.00", places=2, allow_nan=False, allow_infinity=False),
    mult=st.decimals(min_value="0.50", max_value="1.50", places=3, allow_nan=False, allow_infinity=False),
    held=st.integers(min_value=0, max_value=100),
    sell_qty=st.integers(min_value=1, max_value=200),
)
@settings(max_examples=80)
def test_price_band_and_no_short_sell_invariants(ref: Decimal, mult: Decimal, held: int, sell_qty: int) -> None:
    limits = RiskLimits(default_price_band_pct=Decimal("20.0"))
    lim_px = (ref * mult).quantize(Decimal("0.01"))
    pos = (Position("RELIANCE", held, ref, ref, ref * held, Decimal("0")),) if held > 0 else ()
    snap = PortfolioSnapshot(
        as_of=_NOW, cash_inr=Decimal("1000000"), holdings_value_inr=ref * held,
        equity_inr=Decimal("1000000") + ref * held, peak_equity_inr=Decimal("1000000") + ref * held,
        day_start_equity_inr=Decimal("1000000") + ref * held, daily_pnl_pct=Decimal("0"),
        drawdown_from_peak_pct=Decimal("0"), gross_exposure_pct=Decimal("0"), positions=pos,
    )
    order = OrderRequest("o", "i", "RELIANCE", OrderSide.SELL, sell_qty, lim_px, ref, _NOW, reference_close=ref)
    ctx = OrderCheckContext(
        order=order, approved=None, approval_valid=False, approval_error="", approval_already_used=False,
        kill_switch_state=KillSwitchState(armed=False), limits=limits,
        known_symbols=frozenset({"RELIANCE"}), snapshot=snap, now_utc=_NOW,
        is_duplicate_key=False, recent_ops_count=0, daily_order_count=0,
        reconciliation=ReconciliationStatus(_NOW, True),
    )
    in_band = (ref * Decimal("0.80")) <= lim_px <= (ref * Decimal("1.20"))
    assert check_price_band(ctx).passed == in_band
    assert check_no_short_sell(ctx).passed == (sell_qty <= held)


@given(
    new_qty=st.integers(min_value=1, max_value=500),
    new_price=st.decimals(min_value="10.00", max_value="5000.00", places=2, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=50)
def test_any_order_mutation_invalidates_owner_signature(new_qty: int, new_price: Decimal) -> None:
    signer = ApprovalSigner(b"test-owner-approval-key")
    base = OrderRequest("ord", "idem", "INFY", OrderSide.BUY, 10, Decimal("1500.00"), Decimal("1500.00"), _NOW)
    apr = signer.sign(
        approval_id="apr_sig", order=base, owner_id="owner", approved_at=_NOW, expires_at=_NOW + timedelta(hours=1)
    )
    assert signer.verify(apr, _NOW)[0] is True
    if new_qty != 10:
        assert signer.verify(replace(apr, order=replace(base, quantity=new_qty)), _NOW)[0] is False
    if new_price != Decimal("1500.00"):
        assert signer.verify(replace(apr, order=replace(base, limit_price=new_price)), _NOW)[0] is False


@given(days_offset=st.integers(min_value=0, max_value=2200))
@settings(max_examples=60)
def test_dated_cost_schedules_cover_every_date_uniquely(days_offset: int) -> None:
    d = date(2020, 7, 1) + timedelta(days=days_offset)
    matches = [
        s for s in _SCHEDULES if d >= s.effective_from and (s.effective_to is None or d <= s.effective_to)
    ]
    assert len(matches) == 1
    assert resolve_cost_schedule(d, _SCHEDULES).name == matches[0].name


def test_audit_chain_and_anchor_property_sequence(tmp_path: Path) -> None:
    clk = FixedClock(_NOW)
    anchor = AppendOnlyFileAnchor(tmp_path / "p_anc.jsonl")
    log = SqliteAuditLog(db_path=tmp_path / "p_aud.db", signing_key=b"prop-key", clock=clk, anchor_port=anchor)
    for i in range(15):
        log.append(DomainEvent("tick", "owner", ActorRole.OWNER, {"n": i}))
        clk.advance(1.0)
    rep = log.verify_integrity()
    assert rep.ok is True and rep.entry_count == 15 and rep.anchored_seq == 15
