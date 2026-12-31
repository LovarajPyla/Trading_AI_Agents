"""Pure composable Decimal risk checks (OCP + SRP + zero float math).

Every check accepts an immutable `OrderCheckContext` and returns a `CheckOutcome`.
Adding a new risk rule requires adding one function — zero changes to OrderGate logic.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from trading_firm.domain.types import (
    ApprovedOrder,
    AutoTripRuleId,
    CheckOutcome,
    InstrumentType,
    KillSwitchState,
    OrderRequest,
    OrderSide,
    PortfolioSnapshot,
    ReconciliationStatus,
    RiskLimits,
)

_IST = ZoneInfo("Asia/Kolkata")
_ZERO = Decimal("0")
_ONE = Decimal("1")
_HUNDRED = Decimal("100")
_DEFAULT_STOP_FRAC = Decimal("0.05")


@dataclass(frozen=True)
class OrderCheckContext:
    order: OrderRequest
    approved: ApprovedOrder | None
    approval_valid: bool
    approval_error: str
    approval_already_used: bool
    kill_switch_state: KillSwitchState
    limits: RiskLimits
    known_symbols: frozenset[str]
    snapshot: PortfolioSnapshot
    now_utc: datetime
    is_duplicate_key: bool
    recent_ops_count: int
    daily_order_count: int
    reconciliation: ReconciliationStatus | None


RiskCheckFn = Callable[[OrderCheckContext], CheckOutcome]


def _parse_hhmm(raw: str) -> time:
    hh, mm = raw.split(":", 1)
    return time(hour=int(hh), minute=int(mm))


def check_kill_switch_disarmed(ctx: OrderCheckContext) -> CheckOutcome:
    if ctx.kill_switch_state.armed:
        return CheckOutcome(
            AutoTripRuleId.KILL_SWITCH_ARMED,
            False,
            f"Kill switch is ARMED: {ctx.kill_switch_state.reason}",
        )
    return CheckOutcome(AutoTripRuleId.KILL_SWITCH_ARMED, True)


def check_approved_order(ctx: OrderCheckContext) -> CheckOutcome:
    if not ctx.limits.require_owner_approval:
        return CheckOutcome(AutoTripRuleId.APPROVAL_INVALID, True)
    if ctx.approved is None:
        return CheckOutcome(
            AutoTripRuleId.APPROVAL_INVALID,
            False,
            "Owner-signed ApprovedOrder is required",
        )
    if not ctx.approval_valid:
        return CheckOutcome(
            AutoTripRuleId.APPROVAL_INVALID,
            False,
            ctx.approval_error or "ApprovedOrder verification failed",
        )
    if ctx.approval_already_used:
        return CheckOutcome(
            AutoTripRuleId.APPROVAL_INVALID,
            False,
            f"ApprovedOrder '{ctx.approved.approval_id}' was already consumed (single-use)",
        )
    return CheckOutcome(AutoTripRuleId.APPROVAL_INVALID, True)


def check_instrument_allowed(ctx: OrderCheckContext) -> CheckOutcome:
    allowed = ctx.order.instrument_type == InstrumentType.EQUITY_CASH or ctx.limits.allow_fno
    if not allowed:
        return CheckOutcome(
            AutoTripRuleId.INSTRUMENT_BANNED,
            False,
            f"Instrument type {ctx.order.instrument_type.value} blocked (no F&O in V1)",
        )
    return CheckOutcome(AutoTripRuleId.INSTRUMENT_BANNED, True)


def check_known_symbol(ctx: OrderCheckContext) -> CheckOutcome:
    if ctx.known_symbols and ctx.order.symbol not in ctx.known_symbols:
        return CheckOutcome(
            AutoTripRuleId.UNKNOWN_SYMBOL,
            False,
            f"Unknown symbol '{ctx.order.symbol}' not in approved universe",
        )
    return CheckOutcome(AutoTripRuleId.UNKNOWN_SYMBOL, True)


def check_positive_qty_price(ctx: OrderCheckContext) -> CheckOutcome:
    ok = (
        ctx.order.quantity > 0
        and ctx.order.limit_price > _ZERO
        and ctx.order.last_price > _ZERO
    )
    if not ok:
        return CheckOutcome(
            AutoTripRuleId.INVALID_QTY_PRICE,
            False,
            "Quantity, limit price, and last price must all be positive",
        )
    return CheckOutcome(AutoTripRuleId.INVALID_QTY_PRICE, True)


def check_market_hours(ctx: OrderCheckContext) -> CheckOutcome:
    if not ctx.limits.enforce_market_hours:
        return CheckOutcome(AutoTripRuleId.OUTSIDE_MARKET_HOURS, True)
    now_ist = ctx.now_utc.astimezone(_IST)
    if now_ist.weekday() >= 5:
        return CheckOutcome(
            AutoTripRuleId.OUTSIDE_MARKET_HOURS,
            False,
            f"Market closed (weekend): {now_ist.date().isoformat()}",
        )
    if now_ist.date() in ctx.limits.holidays:
        return CheckOutcome(
            AutoTripRuleId.OUTSIDE_MARKET_HOURS,
            False,
            f"Market closed (holiday): {now_ist.date().isoformat()}",
        )
    open_t = _parse_hhmm(ctx.limits.market_open_ist)
    close_t = _parse_hhmm(ctx.limits.market_close_ist)
    cur_t = now_ist.time().replace(tzinfo=None)
    if not (open_t <= cur_t < close_t):
        return CheckOutcome(
            AutoTripRuleId.OUTSIDE_MARKET_HOURS,
            False,
            f"Outside NSE market hours ({ctx.limits.market_open_ist}-{ctx.limits.market_close_ist} IST): {cur_t.strftime('%H:%M')}",
        )
    return CheckOutcome(AutoTripRuleId.OUTSIDE_MARKET_HOURS, True)


def check_fresh_data(ctx: OrderCheckContext) -> CheckOutcome:
    age_sec = (ctx.now_utc - ctx.order.data_timestamp.astimezone(UTC)).total_seconds()
    if age_sec > ctx.limits.max_data_age_seconds:
        return CheckOutcome(
            AutoTripRuleId.STALE_MARKET_DATA,
            False,
            f"Stale market data for {ctx.order.symbol} ({age_sec:.0f}s > {ctx.limits.max_data_age_seconds}s)",
        )
    return CheckOutcome(AutoTripRuleId.STALE_MARKET_DATA, True)


def check_price_deviation(ctx: OrderCheckContext) -> CheckOutcome:
    if ctx.order.last_price <= _ZERO:
        return CheckOutcome(AutoTripRuleId.PRICE_DEVIATION, False, "Last price must be positive")
    dev_pct = abs(ctx.order.limit_price - ctx.order.last_price) / ctx.order.last_price * _HUNDRED
    if dev_pct > ctx.limits.max_price_deviation_pct:
        return CheckOutcome(
            AutoTripRuleId.PRICE_DEVIATION,
            False,
            f"Price deviation {dev_pct:.2f}% exceeds limit {ctx.limits.max_price_deviation_pct:.2f}%",
        )
    return CheckOutcome(AutoTripRuleId.PRICE_DEVIATION, True)


def check_price_band(ctx: OrderCheckContext) -> CheckOutcome:
    ref = ctx.order.reference_close if ctx.order.reference_close is not None else ctx.order.last_price
    if ref <= _ZERO:
        return CheckOutcome(AutoTripRuleId.PRICE_BAND_VIOLATION, False, "Reference close must be positive")
    band_pct = ctx.limits.price_bands_pct.get(ctx.order.symbol, ctx.limits.default_price_band_pct)
    frac = band_pct / _HUNDRED
    lower = ref * (_ONE - frac)
    upper = ref * (_ONE + frac)
    if not (lower <= ctx.order.limit_price <= upper):
        return CheckOutcome(
            AutoTripRuleId.PRICE_BAND_VIOLATION,
            False,
            f"Limit price {ctx.order.limit_price} outside circuit band [{lower:.2f}, {upper:.2f}] (+/-{band_pct}%)",
        )
    return CheckOutcome(AutoTripRuleId.PRICE_BAND_VIOLATION, True)


def check_max_order_value(ctx: OrderCheckContext) -> CheckOutcome:
    notional = Decimal(ctx.order.quantity) * ctx.order.limit_price
    if notional > ctx.limits.max_order_value_inr:
        return CheckOutcome(
            AutoTripRuleId.MAX_ORDER_VALUE,
            False,
            f"Order value INR {notional:.2f} exceeds max_order_value_inr INR {ctx.limits.max_order_value_inr:.2f}",
        )
    return CheckOutcome(AutoTripRuleId.MAX_ORDER_VALUE, True)


def check_not_duplicate(ctx: OrderCheckContext) -> CheckOutcome:
    if ctx.is_duplicate_key:
        return CheckOutcome(
            AutoTripRuleId.DUPLICATE_ORDER,
            False,
            f"Duplicate order idempotency_key '{ctx.order.idempotency_key}'",
        )
    return CheckOutcome(AutoTripRuleId.DUPLICATE_ORDER, True)


def check_rate_limit_ops(ctx: OrderCheckContext) -> CheckOutcome:
    if ctx.recent_ops_count >= ctx.limits.max_orders_per_second:
        return CheckOutcome(
            AutoTripRuleId.RATE_LIMIT_OPS,
            False,
            f"Order rate exceeded ({ctx.limits.max_orders_per_second} orders/sec max)",
        )
    return CheckOutcome(AutoTripRuleId.RATE_LIMIT_OPS, True)


def check_rate_limit_daily(ctx: OrderCheckContext) -> CheckOutcome:
    if ctx.daily_order_count >= ctx.limits.max_orders_per_day:
        return CheckOutcome(
            AutoTripRuleId.RATE_LIMIT_DAILY,
            False,
            f"Daily order cap exceeded ({ctx.limits.max_orders_per_day} orders/day max)",
        )
    return CheckOutcome(AutoTripRuleId.RATE_LIMIT_DAILY, True)


def check_reconciliation(ctx: OrderCheckContext) -> CheckOutcome:
    rec = ctx.reconciliation
    if rec is None:
        return CheckOutcome(
            AutoTripRuleId.RECONCILIATION_STALE,
            False,
            "Pre-trade broker reconciliation has never completed",
        )
    age_sec = (ctx.now_utc - rec.checked_at.astimezone(UTC)).total_seconds()
    if age_sec > ctx.limits.max_reconcile_age_seconds:
        return CheckOutcome(
            AutoTripRuleId.RECONCILIATION_STALE,
            False,
            f"Broker reconciliation stale ({age_sec:.0f}s > {ctx.limits.max_reconcile_age_seconds}s)",
        )
    if not rec.matched:
        return CheckOutcome(
            AutoTripRuleId.POSITION_MISMATCH,
            False,
            f"Broker reconciliation mismatch: {'; '.join(rec.mismatches)}",
        )
    return CheckOutcome(AutoTripRuleId.POSITION_MISMATCH, True)


def check_peak_drawdown(ctx: OrderCheckContext) -> CheckOutcome:
    if ctx.snapshot.drawdown_from_peak_pct >= ctx.limits.max_peak_drawdown_pct:
        return CheckOutcome(
            AutoTripRuleId.PEAK_DRAWDOWN_BREACH,
            False,
            f"Peak drawdown {ctx.snapshot.drawdown_from_peak_pct:.2f}% >= {ctx.limits.max_peak_drawdown_pct:.2f}% halt",
        )
    return CheckOutcome(AutoTripRuleId.PEAK_DRAWDOWN_BREACH, True)


def check_daily_loss(ctx: OrderCheckContext) -> CheckOutcome:
    if ctx.order.side != OrderSide.BUY:
        return CheckOutcome(AutoTripRuleId.DAILY_LOSS_BREACH, True)
    if ctx.snapshot.daily_pnl_pct <= -ctx.limits.max_daily_loss_pct:
        return CheckOutcome(
            AutoTripRuleId.DAILY_LOSS_BREACH,
            False,
            f"Daily PnL {ctx.snapshot.daily_pnl_pct:.2f}% breached -{ctx.limits.max_daily_loss_pct:.2f}% halt",
        )
    return CheckOutcome(AutoTripRuleId.DAILY_LOSS_BREACH, True)


def check_position_cap(ctx: OrderCheckContext) -> CheckOutcome:
    if ctx.order.side != OrderSide.BUY:
        return CheckOutcome(AutoTripRuleId.POSITION_CAP, True)
    equity = ctx.snapshot.equity_inr
    if equity <= _ZERO:
        return CheckOutcome(AutoTripRuleId.POSITION_CAP, False, "Account equity must be positive")
    existing = next((p for p in ctx.snapshot.positions if p.symbol == ctx.order.symbol), None)
    notional = Decimal(ctx.order.quantity) * ctx.order.limit_price
    new_pos_value = (existing.market_value if existing else _ZERO) + notional
    new_pos_pct = (new_pos_value / equity) * _HUNDRED
    if new_pos_pct > ctx.limits.max_position_pct:
        return CheckOutcome(
            AutoTripRuleId.POSITION_CAP,
            False,
            f"Position {ctx.order.symbol} would be {new_pos_pct:.2f}% > {ctx.limits.max_position_pct:.2f}% cap",
        )
    return CheckOutcome(AutoTripRuleId.POSITION_CAP, True)


def check_no_leverage(ctx: OrderCheckContext) -> CheckOutcome:
    if ctx.order.side != OrderSide.BUY or ctx.limits.allow_leverage:
        return CheckOutcome(AutoTripRuleId.NO_LEVERAGE, True)
    notional = Decimal(ctx.order.quantity) * ctx.order.limit_price
    if notional > ctx.snapshot.cash_inr:
        return CheckOutcome(
            AutoTripRuleId.NO_LEVERAGE,
            False,
            f"Insufficient cash INR {ctx.snapshot.cash_inr:.2f} for buy notional INR {notional:.2f}",
        )
    return CheckOutcome(AutoTripRuleId.NO_LEVERAGE, True)


def check_risk_per_trade(ctx: OrderCheckContext) -> CheckOutcome:
    if ctx.order.side != OrderSide.BUY:
        return CheckOutcome(AutoTripRuleId.RISK_PER_TRADE, True)
    equity = ctx.snapshot.equity_inr
    if equity <= _ZERO:
        return CheckOutcome(AutoTripRuleId.RISK_PER_TRADE, False, "Account equity must be positive")
    notional = Decimal(ctx.order.quantity) * ctx.order.limit_price
    if ctx.order.stop_loss_price is not None and ctx.order.stop_loss_price < ctx.order.limit_price:
        risk_amount = (ctx.order.limit_price - ctx.order.stop_loss_price) * Decimal(ctx.order.quantity)
    else:
        risk_amount = notional * _DEFAULT_STOP_FRAC
    trade_risk_pct = (risk_amount / equity) * _HUNDRED
    if trade_risk_pct > ctx.limits.max_risk_per_trade_pct:
        return CheckOutcome(
            AutoTripRuleId.RISK_PER_TRADE,
            False,
            f"Risk per trade {trade_risk_pct:.2f}% exceeds {ctx.limits.max_risk_per_trade_pct:.2f}% cap",
        )
    return CheckOutcome(AutoTripRuleId.RISK_PER_TRADE, True)


def check_no_short_sell(ctx: OrderCheckContext) -> CheckOutcome:
    if ctx.order.side != OrderSide.SELL:
        return CheckOutcome(AutoTripRuleId.NO_SHORT_SELL, True)
    existing = next((p for p in ctx.snapshot.positions if p.symbol == ctx.order.symbol), None)
    held_qty = existing.quantity if existing else 0
    if ctx.order.quantity > held_qty:
        return CheckOutcome(
            AutoTripRuleId.NO_SHORT_SELL,
            False,
            f"Cannot sell {ctx.order.quantity} of {ctx.order.symbol}; only {held_qty} held",
        )
    return CheckOutcome(AutoTripRuleId.NO_SHORT_SELL, True)


DEFAULT_RISK_CHECKS: tuple[RiskCheckFn, ...] = (
    check_kill_switch_disarmed,
    check_approved_order,
    check_instrument_allowed,
    check_known_symbol,
    check_positive_qty_price,
    check_market_hours,
    check_fresh_data,
    check_price_deviation,
    check_price_band,
    check_max_order_value,
    check_not_duplicate,
    check_rate_limit_ops,
    check_rate_limit_daily,
    check_reconciliation,
    check_peak_drawdown,
    check_daily_loss,
    check_position_cap,
    check_no_leverage,
    check_risk_per_trade,
    check_no_short_sell,
)
