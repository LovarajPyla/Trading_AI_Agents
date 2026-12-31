"""Declarative auto-trip policy table — single source of truth for OrderGate & KillSwitch reactions."""

from __future__ import annotations

from dataclasses import dataclass

from trading_firm.domain.types import AutoTripAction, AutoTripRuleId


@dataclass(frozen=True)
class AutoTripPolicy:
    rule_id: AutoTripRuleId
    action: AutoTripAction
    severity: str
    description: str
    threshold_count: int = 1
    window_seconds: int = 0


AUTO_TRIP_POLICIES: dict[AutoTripRuleId, AutoTripPolicy] = {
    AutoTripRuleId.KILL_SWITCH_ARMED: AutoTripPolicy(
        AutoTripRuleId.KILL_SWITCH_ARMED, AutoTripAction.REJECT_ONLY, "CRITICAL",
        "Kill switch already armed; reject order.",
    ),
    AutoTripRuleId.APPROVAL_INVALID: AutoTripPolicy(
        AutoTripRuleId.APPROVAL_INVALID, AutoTripAction.REJECT_ONLY, "CRITICAL",
        "Missing, forged, expired, or replayed ApprovedOrder.",
    ),
    AutoTripRuleId.INSTRUMENT_BANNED: AutoTripPolicy(
        AutoTripRuleId.INSTRUMENT_BANNED, AutoTripAction.REJECT_ONLY, "WARNING",
        "Non-cash instrument blocked (F&O disabled).",
    ),
    AutoTripRuleId.UNKNOWN_SYMBOL: AutoTripPolicy(
        AutoTripRuleId.UNKNOWN_SYMBOL, AutoTripAction.REJECT_ONLY, "WARNING",
        "Symbol not in approved universe.",
    ),
    AutoTripRuleId.INVALID_QTY_PRICE: AutoTripPolicy(
        AutoTripRuleId.INVALID_QTY_PRICE, AutoTripAction.REJECT_ONLY, "WARNING",
        "Non-positive quantity, limit price, or last price.",
    ),
    AutoTripRuleId.OUTSIDE_MARKET_HOURS: AutoTripPolicy(
        AutoTripRuleId.OUTSIDE_MARKET_HOURS, AutoTripAction.REJECT_ONLY, "WARNING",
        "Order submitted outside NSE cash session or on holiday.",
    ),
    AutoTripRuleId.STALE_MARKET_DATA: AutoTripPolicy(
        AutoTripRuleId.STALE_MARKET_DATA, AutoTripAction.TRIP_KILL_SWITCH, "CRITICAL",
        "Market data exceeded max_data_age_seconds; auto-trip kill switch.",
    ),
    AutoTripRuleId.PRICE_DEVIATION: AutoTripPolicy(
        AutoTripRuleId.PRICE_DEVIATION, AutoTripAction.REJECT_ONLY, "WARNING",
        "Limit price deviated from last traded price beyond limit.",
    ),
    AutoTripRuleId.PRICE_BAND_VIOLATION: AutoTripPolicy(
        AutoTripRuleId.PRICE_BAND_VIOLATION, AutoTripAction.REJECT_ONLY, "WARNING",
        "Limit price outside exchange circuit price band.",
    ),
    AutoTripRuleId.MAX_ORDER_VALUE: AutoTripPolicy(
        AutoTripRuleId.MAX_ORDER_VALUE, AutoTripAction.REJECT_ONLY, "WARNING",
        "Order notional exceeded max_order_value_inr.",
    ),
    AutoTripRuleId.DUPLICATE_ORDER: AutoTripPolicy(
        AutoTripRuleId.DUPLICATE_ORDER, AutoTripAction.REJECT_ONLY, "WARNING",
        "Duplicate idempotency_key rejected.",
    ),
    AutoTripRuleId.RATE_LIMIT_OPS: AutoTripPolicy(
        AutoTripRuleId.RATE_LIMIT_OPS, AutoTripAction.REJECT_ONLY, "WARNING",
        "Orders per second cap reached.",
    ),
    AutoTripRuleId.RATE_LIMIT_DAILY: AutoTripPolicy(
        AutoTripRuleId.RATE_LIMIT_DAILY, AutoTripAction.REJECT_ONLY, "WARNING",
        "Daily order cap reached.",
    ),
    AutoTripRuleId.RECONCILIATION_STALE: AutoTripPolicy(
        AutoTripRuleId.RECONCILIATION_STALE, AutoTripAction.TRIP_KILL_SWITCH, "CRITICAL",
        "Pre-trade broker reconciliation missing or stale; auto-trip kill switch.",
    ),
    AutoTripRuleId.POSITION_MISMATCH: AutoTripPolicy(
        AutoTripRuleId.POSITION_MISMATCH, AutoTripAction.TRIP_KILL_SWITCH, "CRITICAL",
        "Broker positions do not match expected internal ledger; auto-trip kill switch.",
    ),
    AutoTripRuleId.PEAK_DRAWDOWN_BREACH: AutoTripPolicy(
        AutoTripRuleId.PEAK_DRAWDOWN_BREACH, AutoTripAction.TRIP_KILL_SWITCH, "CRITICAL",
        "Equity drawdown from peak reached halt threshold; auto-trip kill switch.",
    ),
    AutoTripRuleId.DAILY_LOSS_BREACH: AutoTripPolicy(
        AutoTripRuleId.DAILY_LOSS_BREACH, AutoTripAction.TRIP_KILL_SWITCH, "CRITICAL",
        "Daily loss breached limit; halt new buys and auto-trip kill switch.",
    ),
    AutoTripRuleId.POSITION_CAP: AutoTripPolicy(
        AutoTripRuleId.POSITION_CAP, AutoTripAction.REJECT_ONLY, "WARNING",
        "Single-stock weight exceeded max_position_pct.",
    ),
    AutoTripRuleId.NO_LEVERAGE: AutoTripPolicy(
        AutoTripRuleId.NO_LEVERAGE, AutoTripAction.REJECT_ONLY, "WARNING",
        "Buy notional exceeded available cash with leverage disabled.",
    ),
    AutoTripRuleId.RISK_PER_TRADE: AutoTripPolicy(
        AutoTripRuleId.RISK_PER_TRADE, AutoTripAction.REJECT_ONLY, "WARNING",
        "Risk to stop-loss exceeded max_risk_per_trade_pct.",
    ),
    AutoTripRuleId.NO_SHORT_SELL: AutoTripPolicy(
        AutoTripRuleId.NO_SHORT_SELL, AutoTripAction.REJECT_ONLY, "WARNING",
        "Sell quantity exceeded held shares (short selling disabled).",
    ),
    AutoTripRuleId.CONSECUTIVE_EXECUTION_ERRORS: AutoTripPolicy(
        AutoTripRuleId.CONSECUTIVE_EXECUTION_ERRORS, AutoTripAction.TRIP_KILL_SWITCH, "CRITICAL",
        "Consecutive broker execution errors within rolling window; auto-trip kill switch.",
        threshold_count=3,
        window_seconds=300,
    ),
    AutoTripRuleId.AUDIT_ANCHOR_FAILURE: AutoTripPolicy(
        AutoTripRuleId.AUDIT_ANCHOR_FAILURE, AutoTripAction.TRIP_KILL_SWITCH, "CRITICAL",
        "External audit anchor publish failed; auto-trip kill switch.",
    ),
}


def rules_requiring_trip(failed_rules: list[AutoTripRuleId]) -> tuple[AutoTripRuleId, ...]:
    return tuple(
        r for r in failed_rules if AUTO_TRIP_POLICIES[r].action == AutoTripAction.TRIP_KILL_SWITCH
    )
