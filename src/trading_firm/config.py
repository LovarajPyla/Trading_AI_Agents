"""Configuration loader for firm.yaml, models.yaml, dated cost schedules, and Decimal limits."""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from trading_firm.domain.costs import validate_cost_schedules
from trading_firm.domain.types import CostSchedule, RiskLimits


def find_project_root(start: Path | None = None) -> Path:
    env_root = os.environ.get("TRADING_FIRM_ROOT")
    if env_root:
        return Path(env_root).resolve()
    origin = (start or Path(__file__).resolve()).resolve()
    for parent in [origin, *origin.parents]:
        if (parent / "config" / "firm.yaml").exists():
            return parent
    return Path.cwd().resolve()


class FirmSection(BaseModel):
    name: str = "AI Trading Firm (V1 Paper)"
    market: str = "NSE_CASH"
    universe: str = "NIFTY_100_PIT"
    mode: Literal["paper", "live"] = "paper"
    live_acknowledged: bool = False
    allow_dev_self_sign: bool = False
    initial_capital_inr: str = "1000000.00"
    db_path: str = "data/trading_firm.db"
    kill_switch_file: str = "data/kill_switch.state"
    audit_anchor_file: str = "data/audit_anchors.jsonl"
    calendar_file: str = "config/calendars/nse_eq.yaml"
    specs_dir: str = "specs"
    timezone: str = "Asia/Kolkata"


class RiskLimitsConfig(BaseModel):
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
    price_bands_pct: dict[str, Decimal] = Field(default_factory=dict)
    enforce_market_hours: bool = False
    market_open_ist: str = "09:15"
    market_close_ist: str = "15:30"
    holidays: list[str] = Field(default_factory=list)
    max_reconcile_age_seconds: int = 3600
    auto_trip_on_error_count: int = 3
    auto_trip_error_window_seconds: int = 300
    require_owner_approval: bool = True


class StrategyConfig(BaseModel):
    name: str = "nifty100_momentum_ewma"
    lookback_days: int = 252
    min_lookback_days: int = 126
    skip_recent_days: int = 21
    top_n_holdings: int = 12
    rebalance_frequency: Literal["monthly"] = "monthly"
    ewma_vol_target_pct: float = 12.0
    ewma_lambda: float = 0.94
    max_gross_exposure_pct: float = 100.0
    no_trade_band_pct: float = 15.0
    holdout_split_ratio: float = 0.25
    holdout_start: date = date(2025, 9, 23)
    enable_ai_veto: bool = True
    veto_lag_days: int = 1
    veto_expiry_days: int = 30
    max_survivorship_missing_pct: Decimal = Decimal("2.0")
    ca_factor_tolerance_pct: Decimal = Decimal("15.0")
    dividend_adjustment: Literal["excluded"] = "excluded"
    require_provider_receipt: bool = False


class CostModelConfig(BaseModel):
    brokerage_pct: float = 0.0
    brokerage_flat_inr: float = 0.0
    stt_delivery_pct: float = 0.1
    exchange_txn_pct: float = 0.00325
    sebi_turnover_pct: float = 0.0001
    stamp_duty_buy_pct: float = 0.015
    gst_pct: float = 18.0
    slippage_bps: float = 10.0


class CostScheduleConfig(BaseModel):
    name: str
    effective_from: date
    effective_to: date | None = None
    brokerage_pct: Decimal = Decimal("0.0")
    brokerage_flat_inr: Decimal = Decimal("0.00")
    stt_delivery_buy_pct: Decimal = Decimal("0.1")
    stt_delivery_sell_pct: Decimal = Decimal("0.1")
    exchange_txn_pct: Decimal = Decimal("0.00297")
    sebi_turnover_pct: Decimal = Decimal("0.0001")
    stamp_duty_buy_pct: Decimal = Decimal("0.015")
    gst_pct: Decimal = Decimal("18.0")
    slippage_bps: Decimal = Decimal("10.0")


class GovernanceConfig(BaseModel):
    max_rework_rounds: int = 2
    max_steps_per_agent: int = 8
    max_seconds_per_agent: int = 60
    max_tokens_per_agent: int = 8000
    daily_llm_spend_cap_usd: float = 5.0
    approval_timeout_hours: int = 24


class RoleModelConfig(BaseModel):
    provider: Literal["mock", "anthropic", "openai", "gemini", "openai_compat"] = "mock"
    model: str = "mock-deterministic"
    temperature: float = 0.1
    cost_per_1k_input_usd: float = 0.0
    cost_per_1k_output_usd: float = 0.0


class ModelsConfig(BaseModel):
    default_provider: Literal["mock", "anthropic", "openai", "gemini", "openai_compat"] = "mock"
    roles: dict[str, RoleModelConfig] = Field(default_factory=dict)

    def for_role(self, role: str) -> RoleModelConfig:
        cfg = self.roles.get(role)
        if cfg is None:
            return RoleModelConfig(
                provider=self.default_provider, model=f"{self.default_provider}-default"
            )
        return cfg

    def models_are_independent(self, role_a: str, role_b: str) -> bool:
        return self.for_role(role_a).model != self.for_role(role_b).model


class FirmConfig(BaseModel):
    root_dir: Path = Field(default_factory=find_project_root)
    firm: FirmSection = Field(default_factory=FirmSection)
    risk_limits: RiskLimitsConfig = Field(default_factory=RiskLimitsConfig)
    strategy: StrategyConfig = Field(default_factory=StrategyConfig)
    costs: CostModelConfig = Field(default_factory=CostModelConfig)
    cost_schedules: list[CostScheduleConfig] = Field(default_factory=list)
    governance: GovernanceConfig = Field(default_factory=GovernanceConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)

    def resolve_path(self, rel_or_abs: str) -> Path:
        p = Path(rel_or_abs)
        return p if p.is_absolute() else (self.root_dir / p)

    @property
    def db_file(self) -> Path:
        env_url = os.environ.get("TRADING_FIRM_DB_URL", "")
        if env_url.startswith("sqlite:///"):
            return self.resolve_path(env_url.removeprefix("sqlite:///"))
        return self.resolve_path(self.firm.db_path)

    @property
    def kill_switch_path(self) -> Path:
        return self.resolve_path(self.firm.kill_switch_file)

    @property
    def audit_anchor_path(self) -> Path:
        env_path = os.environ.get("TRADING_FIRM_AUDIT_ANCHOR_FILE", "").strip()
        if env_path:
            return self.resolve_path(env_path)
        return self.resolve_path(self.firm.audit_anchor_file)

    @property
    def specs_path(self) -> Path:
        return self.resolve_path(self.firm.specs_dir)

    @property
    def calendar_path(self) -> Path:
        return self.resolve_path(self.firm.calendar_file)

    def to_decimal_capital(self) -> Decimal:
        return Decimal(str(self.firm.initial_capital_inr))

    def to_domain_risk_limits(self) -> RiskLimits:
        rl = self.risk_limits
        return RiskLimits(
            max_risk_per_trade_pct=Decimal(str(rl.max_risk_per_trade_pct)),
            max_position_pct=Decimal(str(rl.max_position_pct)),
            max_order_value_inr=Decimal(str(rl.max_order_value_inr)),
            max_daily_loss_pct=Decimal(str(rl.max_daily_loss_pct)),
            max_peak_drawdown_pct=Decimal(str(rl.max_peak_drawdown_pct)),
            allow_fno=rl.allow_fno,
            allow_leverage=rl.allow_leverage,
            max_orders_per_second=rl.max_orders_per_second,
            max_orders_per_day=rl.max_orders_per_day,
            max_data_age_seconds=rl.max_data_age_seconds,
            max_price_deviation_pct=Decimal(str(rl.max_price_deviation_pct)),
            default_price_band_pct=Decimal(str(rl.default_price_band_pct)),
            price_bands_pct={k: Decimal(str(v)) for k, v in rl.price_bands_pct.items()},
            enforce_market_hours=rl.enforce_market_hours,
            market_open_ist=rl.market_open_ist,
            market_close_ist=rl.market_close_ist,
            holidays=frozenset(date.fromisoformat(h) for h in rl.holidays),
            max_reconcile_age_seconds=rl.max_reconcile_age_seconds,
            auto_trip_on_error_count=rl.auto_trip_on_error_count,
            auto_trip_error_window_seconds=rl.auto_trip_error_window_seconds,
            require_owner_approval=rl.require_owner_approval,
        )

    def to_domain_cost_schedules(self) -> tuple[CostSchedule, ...]:
        if not self.cost_schedules:
            c = self.costs
            default = CostSchedule(
                name="default_delivery",
                effective_from=date(2000, 1, 1),
                effective_to=None,
                brokerage_pct=Decimal(str(c.brokerage_pct)),
                brokerage_flat_inr=Decimal(str(c.brokerage_flat_inr)),
                stt_delivery_buy_pct=Decimal(str(c.stt_delivery_pct)),
                stt_delivery_sell_pct=Decimal(str(c.stt_delivery_pct)),
                exchange_txn_pct=Decimal(str(c.exchange_txn_pct)),
                sebi_turnover_pct=Decimal(str(c.sebi_turnover_pct)),
                stamp_duty_buy_pct=Decimal(str(c.stamp_duty_buy_pct)),
                gst_pct=Decimal(str(c.gst_pct)),
                slippage_bps=Decimal(str(c.slippage_bps)),
            )
            return (default,)
        converted = [
            CostSchedule(
                name=s.name,
                effective_from=s.effective_from,
                effective_to=s.effective_to,
                brokerage_pct=Decimal(str(s.brokerage_pct)),
                brokerage_flat_inr=Decimal(str(s.brokerage_flat_inr)),
                stt_delivery_buy_pct=Decimal(str(s.stt_delivery_buy_pct)),
                stt_delivery_sell_pct=Decimal(str(s.stt_delivery_sell_pct)),
                exchange_txn_pct=Decimal(str(s.exchange_txn_pct)),
                sebi_turnover_pct=Decimal(str(s.sebi_turnover_pct)),
                stamp_duty_buy_pct=Decimal(str(s.stamp_duty_buy_pct)),
                gst_pct=Decimal(str(s.gst_pct)),
                slippage_bps=Decimal(str(s.slippage_bps)),
            )
            for s in self.cost_schedules
        ]
        return validate_cost_schedules(converted)


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def load_config(root_dir: Path | None = None) -> FirmConfig:
    root = (root_dir or find_project_root()).resolve()
    firm_raw = _read_yaml(root / "config" / "firm.yaml")
    models_raw = _read_yaml(root / "config" / "models.yaml")

    models_cfg = ModelsConfig.model_validate(models_raw) if models_raw else ModelsConfig()
    env_provider = os.environ.get("TRADING_FIRM_LLM_PROVIDER")
    if env_provider in {"mock", "anthropic", "openai", "gemini", "openai_compat"}:
        models_cfg.default_provider = env_provider  # type: ignore[assignment]
        for role_cfg in models_cfg.roles.values():
            role_cfg.provider = env_provider  # type: ignore[assignment]

    return FirmConfig(
        root_dir=root,
        firm=FirmSection.model_validate(firm_raw.get("firm", {})),
        risk_limits=RiskLimitsConfig.model_validate(firm_raw.get("risk_limits", {})),
        strategy=StrategyConfig.model_validate(firm_raw.get("strategy", {})),
        costs=CostModelConfig.model_validate(firm_raw.get("costs", {})),
        cost_schedules=[
            CostScheduleConfig.model_validate(s) for s in firm_raw.get("cost_schedules", [])
        ],
        governance=GovernanceConfig.model_validate(firm_raw.get("governance", {})),
        models=models_cfg,
    )
