"""Pure Decimal Indian cash equity cost model with validated dated cost schedules."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from trading_firm.domain.types import CostSchedule, OrderSide, TradeCostBreakdown

_HUNDRED = Decimal("100")
_TEN_THOUSAND = Decimal("10000")
_ZERO = Decimal("0")
_Q4 = Decimal("0.0001")
_Q2 = Decimal("0.01")


def quantize_inr(value: Decimal) -> Decimal:
    return value.quantize(_Q2, rounding=ROUND_HALF_UP)


def quantize_fee(value: Decimal) -> Decimal:
    return value.quantize(_Q4, rounding=ROUND_HALF_UP)


def validate_cost_schedules(schedules: list[CostSchedule]) -> tuple[CostSchedule, ...]:
    """Validate schedules are non-empty, ordered, non-overlapping, and gap-free."""
    if not schedules:
        raise ValueError("At least one dated CostSchedule is required")
    ordered = sorted(schedules, key=lambda s: s.effective_from)
    for i, sched in enumerate(ordered):
        if sched.effective_to is not None and sched.effective_to < sched.effective_from:
            raise ValueError(
                f"CostSchedule '{sched.name}' has effective_to < effective_from"
            )
        if i > 0:
            prev = ordered[i - 1]
            if prev.effective_to is None:
                raise ValueError(
                    f"Open-ended CostSchedule '{prev.name}' overlaps '{sched.name}'"
                )
            expected_next = prev.effective_to + timedelta(days=1)
            if sched.effective_from < expected_next:
                raise ValueError(
                    f"CostSchedule '{sched.name}' overlaps '{prev.name}'"
                )
            if sched.effective_from > expected_next:
                raise ValueError(
                    f"Date gap between CostSchedule '{prev.name}' and '{sched.name}'"
                )
    return tuple(ordered)


def resolve_cost_schedule(trade_date: date, schedules: tuple[CostSchedule, ...] | list[CostSchedule]) -> CostSchedule:
    """Return the single CostSchedule active on `trade_date`, or raise ValueError."""
    for sched in schedules:
        in_start = trade_date >= sched.effective_from
        in_end = sched.effective_to is None or trade_date <= sched.effective_to
        if in_start and in_end:
            return sched
    raise ValueError(f"No cost schedule configured for trade date {trade_date.isoformat()}")


def compute_india_equity_costs_decimal(
    notional_inr: Decimal,
    side: OrderSide,
    schedule: CostSchedule,
) -> TradeCostBreakdown:
    """Exact Decimal Indian cash delivery fee + slippage breakdown."""
    notional = max(_ZERO, notional_inr)
    if notional == _ZERO:
        return TradeCostBreakdown(
            schedule_name=schedule.name,
            brokerage=quantize_fee(_ZERO),
            stt=quantize_fee(_ZERO),
            exchange_txn=quantize_fee(_ZERO),
            sebi_fee=quantize_fee(_ZERO),
            stamp_duty=quantize_fee(_ZERO),
            gst=quantize_fee(_ZERO),
            slippage_cost=quantize_fee(_ZERO),
            total_charges=quantize_fee(_ZERO),
            total_all_in=quantize_fee(_ZERO),
        )

    brokerage = schedule.brokerage_flat_inr + (notional * schedule.brokerage_pct / _HUNDRED)
    stt_pct = schedule.stt_delivery_buy_pct if side == OrderSide.BUY else schedule.stt_delivery_sell_pct
    stt = notional * stt_pct / _HUNDRED
    exchange_txn = notional * schedule.exchange_txn_pct / _HUNDRED
    sebi_fee = notional * schedule.sebi_turnover_pct / _HUNDRED
    stamp_duty = (notional * schedule.stamp_duty_buy_pct / _HUNDRED) if side == OrderSide.BUY else _ZERO
    gst = (brokerage + exchange_txn + sebi_fee) * schedule.gst_pct / _HUNDRED
    slippage_cost = notional * schedule.slippage_bps / _TEN_THOUSAND

    b_q = quantize_fee(brokerage)
    stt_q = quantize_fee(stt)
    ex_q = quantize_fee(exchange_txn)
    sebi_q = quantize_fee(sebi_fee)
    stamp_q = quantize_fee(stamp_duty)
    gst_q = quantize_fee(gst)
    slip_q = quantize_fee(slippage_cost)

    total_charges = quantize_fee(b_q + stt_q + ex_q + sebi_q + stamp_q + gst_q)
    total_all_in = quantize_fee(total_charges + slip_q)
    return TradeCostBreakdown(
        schedule_name=schedule.name,
        brokerage=b_q,
        stt=stt_q,
        exchange_txn=ex_q,
        sebi_fee=sebi_q,
        stamp_duty=stamp_q,
        gst=gst_q,
        slippage_cost=slip_q,
        total_charges=total_charges,
        total_all_in=total_all_in,
    )
