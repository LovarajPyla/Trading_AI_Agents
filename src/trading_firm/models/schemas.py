"""Core Pydantic schemas shared across agents, control layer, backtester, CLI, and API."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field

from trading_firm.domain.types import OrderSide as OrderSide  # single canonical enum (B7)


def utc_now() -> datetime:
    return datetime.now(UTC)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:12]}"


class ActorType(StrEnum):
    OWNER = "owner"
    CEO = "ceo"
    RESEARCH_DEPT = "research_dept"
    BACKTEST_DEPT = "backtest_dept"
    EXECUTION_DEPT = "execution_dept"
    CONTROL_LAYER = "control_layer"
    SYSTEM = "system"


class RoleName(StrEnum):
    CEO = "ceo"
    PLANNER = "planner"
    DEVELOPER = "developer"
    TESTER = "tester"
    ANALYSER = "analyser"
    AUTHORISER = "authoriser"


class DepartmentName(StrEnum):
    RESEARCH = "research"
    BACKTEST = "backtest"
    EXECUTION = "execution"


class GateStatus(StrEnum):
    # Status enum label, not a password or credential (suppress B105 false positive)
    PASS = "PASS"  # nosec B105
    FAIL = "FAIL"
    CONDITIONAL = "CONDITIONAL"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    ESCALATED = "ESCALATED"
    BLOCKED_KILL_SWITCH = "BLOCKED_KILL_SWITCH"
    BLOCKED_BUDGET = "BLOCKED_BUDGET"


class InstrumentType(StrEnum):
    EQUITY_CASH = "EQUITY_CASH"
    FUTURES = "FUTURES"
    OPTIONS = "OPTIONS"


class SourceCitation(BaseModel):
    index: int
    tool: str
    query: str
    source: str
    as_of: str

    def format_line(self) -> str:
        return f"[{self.index}] {self.tool} {self.query} ({self.source}, as of {self.as_of})"


class OrderRequest(BaseModel):
    order_id: str = Field(default_factory=lambda: new_id("ord"))
    idempotency_key: str
    symbol: str
    side: OrderSide
    quantity: int
    limit_price: float
    last_price: float
    instrument_type: InstrumentType = InstrumentType.EQUITY_CASH
    stop_loss_price: float | None = None
    data_timestamp: datetime = Field(default_factory=utc_now)
    reason: str = ""
    sources: list[SourceCitation] = Field(default_factory=list)
    created_by: ActorType = ActorType.EXECUTION_DEPT
    run_id: str | None = None
    rebalance_date: str | None = None


class OrderCheckResult(BaseModel):
    allowed: bool
    reasons: list[str] = Field(default_factory=list)
    checks: dict[str, bool] = Field(default_factory=dict)


class FillReport(BaseModel):
    fill_id: str = Field(default_factory=lambda: new_id("fill"))
    order_id: str
    symbol: str
    side: OrderSide
    quantity: int
    requested_price: float
    fill_price: float
    notional_inr: float
    total_charges_inr: float
    slippage_bps: float
    filled_at: datetime = Field(default_factory=utc_now)


class Position(BaseModel):
    symbol: str
    quantity: int
    avg_price: float
    last_price: float
    market_value: float
    unrealized_pnl: float
    weight_pct: float = 0.0


class PortfolioSnapshot(BaseModel):
    as_of: datetime = Field(default_factory=utc_now)
    cash_inr: float
    holdings_value_inr: float
    equity_inr: float
    peak_equity_inr: float
    day_start_equity_inr: float
    daily_pnl_pct: float
    drawdown_from_peak_pct: float
    gross_exposure_pct: float
    positions: list[Position] = Field(default_factory=list)


class ApprovalItem(BaseModel):
    approval_id: str = Field(default_factory=lambda: new_id("apr"))
    kind: str = "order"  # "order" | "escalation" | "strategy"
    status: str = "PENDING"  # "PENDING" | "APPROVED" | "REJECTED" | "EXPIRED" | "EXECUTED" | "BLOCKED"
    title: str
    reason: str
    order: OrderRequest | None = None
    sources: list[SourceCitation] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime
    decided_at: datetime | None = None
    decided_by: str | None = None
    decision_note: str = ""
    gate_result: OrderCheckResult | None = None
    fill: FillReport | None = None
    run_id: str | None = None


class KillSwitchState(BaseModel):
    armed: bool = False
    reason: str = ""
    triggered_by: str = ""
    triggered_at: datetime | None = None
    source: str = "normal"  # "manual_owner" | "ceo" | "dept_stop" | "auto_risk" | "fail_closed" | "normal"
    cancelled_pending_orders: int = 0
    error_streak: int = 0
    reset_at: datetime | None = None
    reset_by: str | None = None


class RoleStepResult(BaseModel):
    role: RoleName
    department: DepartmentName
    round_num: int
    model: str
    provider: str
    status: GateStatus
    summary: str
    content: dict[str, Any] = Field(default_factory=dict)
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    sources: list[SourceCitation] = Field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    duration_ms: int = 0
    timestamp: datetime = Field(default_factory=utc_now)


class DepartmentRunResult(BaseModel):
    department: DepartmentName
    run_id: str
    final_status: GateStatus
    rounds_executed: int
    escalated_to_owner: bool = False
    escalation_reason: str = ""
    deliverable: dict[str, Any] = Field(default_factory=dict)
    checklist: dict[str, bool] = Field(default_factory=dict)
    steps: list[RoleStepResult] = Field(default_factory=list)
    sources: list[SourceCitation] = Field(default_factory=list)
    total_cost_usd: float = 0.0
    total_tokens: int = 0
    developer_model: str = ""
    tester_model: str = ""
    analyser_model: str = ""
    independent_models_used: bool = False


class BacktestMetrics(BaseModel):
    start_date: str
    end_date: str
    initial_capital_inr: float
    final_equity_inr: float
    total_return_pct: float
    cagr_pct: float
    annualized_vol_pct: float
    sharpe_ratio: float
    max_drawdown_pct: float
    benchmark_return_pct: float
    benchmark_cagr_pct: float
    benchmark_sharpe: float
    benchmark_max_drawdown_pct: float
    excess_return_pct: float
    total_costs_inr: float
    total_trades: int
    avg_turnover_pct: float
    avg_exposure_pct: float
    vetoed_signals: int = 0


class BacktestReport(BaseModel):
    run_id: str = Field(default_factory=lambda: new_id("bt"))
    strategy_name: str
    params: dict[str, Any]
    full_period: BacktestMetrics
    in_sample: BacktestMetrics
    unseen_holdout: BacktestMetrics
    no_veto_comparison: BacktestMetrics | None = None
    no_veto_checksum: str = ""
    vetoed_trades: list[dict[str, Any]] = Field(default_factory=list)
    holdout_start: str = ""
    holdout_status: str = "SEALED_UNUSED"
    holdout_contaminated: bool = False
    holdout_reused_from_seal: bool = False
    code_hash: str = ""
    data_snapshot_hash: str = ""
    data_source_name: str = ""
    data_is_official: bool = False
    data_is_synthetic: bool = False
    data_adjustment_method: str = ""
    corporate_actions_hash: str = ""
    membership_hash: str = ""
    survivorship_missing_pct: str = "0.00"
    survivorship_warning: str = ""
    excluded_ca_symbols: dict[str, str] = Field(default_factory=dict)
    close_methodology_notes: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    veto_lag_days: int = 1
    veto_expiry_days: int = 30
    in_sample_only: bool = False
    evaluated_at: str = ""
    future_invariance_passed: bool
    determinism_passed: bool
    pit_membership_used: bool
    equity_curve: list[dict[str, Any]] = Field(default_factory=list)
    latest_target_weights: dict[str, float] = Field(default_factory=dict)
    latest_date: str = ""
    latest_prices: dict[str, float] = Field(default_factory=dict)
    latest_ewma_vol_pct: float = 0.0
    vetoed_symbols: list[str] = Field(default_factory=list)
    checksum: str = ""


class FirmCycleResult(BaseModel):
    run_id: str = Field(default_factory=lambda: new_id("cycle"))
    goal: str
    started_at: datetime = Field(default_factory=utc_now)
    finished_at: datetime | None = None
    status: str = "COMPLETED"
    kill_switch_armed: bool = False
    research: DepartmentRunResult | None = None
    backtest: DepartmentRunResult | None = None
    execution: DepartmentRunResult | None = None
    backtest_report: BacktestReport | None = None
    proposed_approvals: list[ApprovalItem] = Field(default_factory=list)
    escalations: list[str] = Field(default_factory=list)
    daily_report_markdown: str = ""
    total_cost_usd: float = 0.0
    total_tokens: int = 0
    sources: list[SourceCitation] = Field(default_factory=list)
