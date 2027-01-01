"""Pure stdlib + Decimal domain types for the hardened Phase 1 control plane.

Zero third-party imports, zero I/O, zero wall-clock calls.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any

# Monotonic clock reading (seconds); never used for prices, quantities, money, or rates.
MonotonicSeconds = float


class CurrencyMismatchError(ValueError):
    """Raised on arithmetic or comparison between Money values of different currencies."""


@dataclass(frozen=True)
class Money:
    """Currency-tagged exact Decimal monetary value object (multi-market safe)."""

    amount: Decimal
    currency: str

    def __post_init__(self) -> None:
        if not isinstance(self.amount, Decimal):
            raise ValueError(f"Money.amount must be Decimal, got {type(self.amount).__name__}")
        if len(self.currency) != 3 or not self.currency.isalpha() or not self.currency.isupper():
            raise ValueError(f"Currency '{self.currency}' must be a 3-letter uppercase ISO 4217 code")

    def _check_currency(self, other: Money) -> None:
        if self.currency != other.currency:
            raise CurrencyMismatchError(
                f"Cannot combine {self.currency} and {other.currency} without explicit FxRatePort conversion"
            )

    def __add__(self, other: Money) -> Money:
        self._check_currency(other)
        return Money(self.amount + other.amount, self.currency)

    def __sub__(self, other: Money) -> Money:
        self._check_currency(other)
        return Money(self.amount - other.amount, self.currency)

    def __mul__(self, factor: Decimal | int) -> Money:
        return Money(self.amount * Decimal(factor), self.currency)

    def __lt__(self, other: Money) -> bool:
        self._check_currency(other)
        return self.amount < other.amount

    def __le__(self, other: Money) -> bool:
        self._check_currency(other)
        return self.amount <= other.amount

    def __gt__(self, other: Money) -> bool:
        self._check_currency(other)
        return self.amount > other.amount

    def __ge__(self, other: Money) -> bool:
        self._check_currency(other)
        return self.amount >= other.amount

    def quantize_minor(self, quantum: Decimal = Decimal("0.01")) -> Money:
        return Money(self.amount.quantize(quantum, rounding=ROUND_HALF_UP), self.currency)

    def convert_to(
        self, target_currency: str, *, fx_rate: Decimal, quantum: Decimal = Decimal("0.01")
    ) -> Money:
        if fx_rate <= Decimal("0"):
            raise ValueError("fx_rate must be positive")
        return Money(self.amount * fx_rate, target_currency).quantize_minor(quantum)


class ActorRole(StrEnum):
    OWNER = "owner"
    CEO = "ceo"
    RESEARCH_DEPT = "research_dept"
    SENTIMENT_DEPT = "sentiment_dept"
    CODING_DEPT = "coding_dept"
    BACKTEST_DEPT = "backtest_dept"
    DEPLOYMENT_DEPT = "deployment_dept"
    EXECUTION_DEPT = "execution_dept"
    CONTROL_LAYER = "control_layer"
    SYSTEM = "system"


class PermissionAction(StrEnum):
    ASSIGN_TASKS = "assign_tasks"
    STOP_AGENT = "stop_agent"
    READ_DATA = "read_data"
    WRITE_REPORTS = "write_reports"
    PROPOSE_ORDERS = "propose_orders"
    APPROVE_ORDERS = "approve_orders"
    CHANGE_RISK_LIMITS = "change_risk_limits"
    DEPLOY_CODE = "deploy_code"
    TRIGGER_KILL_SWITCH = "trigger_kill_switch"
    RESET_KILL_SWITCH = "reset_kill_switch"
    CLOSE_ALL_POSITIONS = "close_all_positions"
    APPROVE_OWN_WORK = "approve_own_work"


class OrderSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class InstrumentType(StrEnum):
    EQUITY_CASH = "EQUITY_CASH"
    FUTURES = "FUTURES"
    OPTIONS = "OPTIONS"


class BrokerOrderStatus(StrEnum):
    """Authoritative order-status lookup result returned by BrokerPort (F5)."""

    FILLED = "FILLED"
    WORKING = "WORKING"
    REJECTED = "REJECTED"
    NOT_FOUND = "NOT_FOUND"
    UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True)
class BrokerOrderLookupResult:
    """Result of querying a broker directly by order_id (no capped fill window)."""

    order_id: str
    status: BrokerOrderStatus
    fill: Fill | None = None
    reason: str = ""


class AutoTripAction(StrEnum):
    REJECT_ONLY = "REJECT_ONLY"
    HALT_BUYS = "HALT_BUYS"
    TRIP_KILL_SWITCH = "TRIP_KILL_SWITCH"


class AutoTripRuleId(StrEnum):
    KILL_SWITCH_ARMED = "KILL_SWITCH_ARMED"
    APPROVAL_INVALID = "APPROVAL_INVALID"
    INSTRUMENT_BANNED = "INSTRUMENT_BANNED"
    UNKNOWN_SYMBOL = "UNKNOWN_SYMBOL"
    INVALID_QTY_PRICE = "INVALID_QTY_PRICE"
    OUTSIDE_MARKET_HOURS = "OUTSIDE_MARKET_HOURS"
    STALE_MARKET_DATA = "STALE_MARKET_DATA"
    PRICE_DEVIATION = "PRICE_DEVIATION"
    PRICE_BAND_VIOLATION = "PRICE_BAND_VIOLATION"
    MAX_ORDER_VALUE = "MAX_ORDER_VALUE"
    DUPLICATE_ORDER = "DUPLICATE_ORDER"
    RATE_LIMIT_OPS = "RATE_LIMIT_OPS"
    RATE_LIMIT_DAILY = "RATE_LIMIT_DAILY"
    RECONCILIATION_STALE = "RECONCILIATION_STALE"
    POSITION_MISMATCH = "POSITION_MISMATCH"
    PEAK_DRAWDOWN_BREACH = "PEAK_DRAWDOWN_BREACH"
    DAILY_LOSS_BREACH = "DAILY_LOSS_BREACH"
    POSITION_CAP = "POSITION_CAP"
    NO_LEVERAGE = "NO_LEVERAGE"
    RISK_PER_TRADE = "RISK_PER_TRADE"
    NO_SHORT_SELL = "NO_SHORT_SELL"
    CONSECUTIVE_EXECUTION_ERRORS = "CONSECUTIVE_EXECUTION_ERRORS"
    AUDIT_ANCHOR_FAILURE = "AUDIT_ANCHOR_FAILURE"


@dataclass(frozen=True)
class ActorIdentity:
    actor_id: str
    role: ActorRole
    issued_at: datetime
    expires_at: datetime
    scopes: frozenset[PermissionAction]
    nonce: str


@dataclass(frozen=True)
class AuthenticatedActor:
    """HMAC-signed identity token verified before any privileged action."""

    identity: ActorIdentity
    signature: str


@dataclass(frozen=True)
class OrderRequest:
    order_id: str
    idempotency_key: str
    symbol: str
    side: OrderSide
    quantity: int
    limit_price: Decimal
    last_price: Decimal
    data_timestamp: datetime
    instrument_type: InstrumentType = InstrumentType.EQUITY_CASH
    reference_close: Decimal | None = None
    stop_loss_price: Decimal | None = None
    reason: str = ""
    run_id: str | None = None


@dataclass(frozen=True)
class ApprovedOrder:
    """Owner-signed, single-use, expiring authorization required by OrderGate.execute()."""

    approval_id: str
    order: OrderRequest
    order_digest: str
    approved_by: str
    approved_at: datetime
    expires_at: datetime
    owner_signature: str
    mode: str = "paper"
    account: str = "paper_default"
    valid_from: datetime | None = None

    @property
    def effective_valid_from(self) -> datetime:
        return self.valid_from if self.valid_from is not None else self.approved_at


@dataclass(frozen=True)
class Fill:
    fill_id: str
    order_id: str
    symbol: str
    side: OrderSide
    quantity: int
    requested_price: Decimal
    fill_price: Decimal
    notional_inr: Decimal
    total_charges_inr: Decimal
    slippage_bps: Decimal
    filled_at: datetime


@dataclass(frozen=True)
class Position:
    symbol: str
    quantity: int
    avg_price: Decimal
    last_price: Decimal
    market_value: Decimal
    unrealized_pnl: Decimal
    weight_pct: Decimal = Decimal("0")


@dataclass(frozen=True)
class PortfolioSnapshot:
    as_of: datetime
    cash_inr: Decimal
    holdings_value_inr: Decimal
    equity_inr: Decimal
    peak_equity_inr: Decimal
    day_start_equity_inr: Decimal
    daily_pnl_pct: Decimal
    drawdown_from_peak_pct: Decimal
    gross_exposure_pct: Decimal
    positions: tuple[Position, ...] = ()


@dataclass(frozen=True)
class KillSwitchState:
    armed: bool
    reason: str = ""
    triggered_by: str = ""
    triggered_at: datetime | None = None
    source: str = "normal"  # "manual_owner" | "ceo" | "dept_stop" | "auto_risk" | "fail_closed" | "normal"
    cancelled_pending_orders: int = 0
    error_timestamps_utc: tuple[datetime, ...] = ()
    reset_at: datetime | None = None
    reset_by: str | None = None


@dataclass(frozen=True)
class RiskLimits:
    max_risk_per_trade_pct: Decimal = Decimal("0.5")
    max_position_pct: Decimal = Decimal("10.0")
    max_order_value_inr: Decimal = Decimal("200000.00")
    max_daily_loss_pct: Decimal = Decimal("2.0")
    max_peak_drawdown_pct: Decimal = Decimal("10.0")
    allow_fno: bool = False
    allow_leverage: bool = False
    max_orders_per_second: int = 5
    max_orders_per_day: int = 25
    max_data_age_seconds: int = 86400
    max_price_deviation_pct: Decimal = Decimal("5.0")
    default_price_band_pct: Decimal = Decimal("20.0")
    price_bands_pct: dict[str, Decimal] = field(default_factory=dict)
    enforce_market_hours: bool = False
    market_open_ist: str = "09:15"
    market_close_ist: str = "15:30"
    holidays: frozenset[date] = field(default_factory=frozenset)
    max_reconcile_age_seconds: int = 3600
    auto_trip_on_error_count: int = 3
    auto_trip_error_window_seconds: int = 300
    require_owner_approval: bool = True


@dataclass(frozen=True)
class CostSchedule:
    name: str
    effective_from: date
    effective_to: date | None
    brokerage_pct: Decimal
    brokerage_flat_inr: Decimal
    stt_delivery_buy_pct: Decimal
    stt_delivery_sell_pct: Decimal
    exchange_txn_pct: Decimal
    sebi_turnover_pct: Decimal
    stamp_duty_buy_pct: Decimal
    gst_pct: Decimal
    slippage_bps: Decimal


@dataclass(frozen=True)
class TradeCostBreakdown:
    schedule_name: str
    brokerage: Decimal
    stt: Decimal
    exchange_txn: Decimal
    sebi_fee: Decimal
    stamp_duty: Decimal
    gst: Decimal
    slippage_cost: Decimal
    total_charges: Decimal
    total_all_in: Decimal


@dataclass(frozen=True)
class CheckOutcome:
    rule_id: AutoTripRuleId
    passed: bool
    reason: str = ""


@dataclass(frozen=True)
class OrderCheckResult:
    allowed: bool
    outcomes: tuple[CheckOutcome, ...]
    trip_rules: tuple[AutoTripRuleId, ...] = ()

    @property
    def reasons(self) -> list[str]:
        return [o.reason for o in self.outcomes if not o.passed and o.reason]

    @property
    def checks(self) -> dict[str, bool]:
        return {o.rule_id.value: o.passed for o in self.outcomes}


@dataclass(frozen=True)
class ReconciliationStatus:
    checked_at: datetime
    matched: bool
    mismatches: tuple[str, ...] = ()


@dataclass(frozen=True)
class DomainEvent:
    event_type: str
    actor_id: str
    actor_role: ActorRole
    payload: dict[str, Any]
    severity: str = "INFO"
    run_id: str | None = None
    schema_version: str = "1.0"


@dataclass(frozen=True)
class AuditEntry:
    seq: int
    schema_version: str
    timestamp: str
    actor_id: str
    actor_role: str
    event_type: str
    run_id: str | None
    severity: str
    payload: dict[str, Any]
    prev_hash: str
    entry_hash: str


@dataclass(frozen=True)
class ChainAnchor:
    seq: int
    entry_hash: str
    anchor_signature: str
    anchored_at: str


@dataclass(frozen=True)
class IntegrityReport:
    ok: bool
    entry_count: int
    anchored_seq: int | None
    detail: str


class IdempotencyTransitionError(ValueError):
    """Raised when a conditional idempotency CAS transition fails (e.g. terminal state or race)."""


@dataclass(frozen=True)
class RecoveryReport:
    """Explicit per-record summary returned by resilient recovery runs."""

    outcomes: dict[str, str]
    errors: dict[str, str]
    conflicts: dict[str, str]

