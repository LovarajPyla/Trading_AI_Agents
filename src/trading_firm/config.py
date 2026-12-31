"""Configuration loader for firm.yaml, models.yaml, and environment overrides."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field


def find_project_root(start: Path | None = None) -> Path:
    """Walk upward from `start` (or this file) to locate config/firm.yaml."""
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
    mode: Literal["paper"] = "paper"
    initial_capital_inr: float = 1_000_000.0
    db_path: str = "data/trading_firm.db"
    kill_switch_file: str = "data/kill_switch.state"
    specs_dir: str = "specs"
    timezone: str = "Asia/Kolkata"


class RiskLimitsConfig(BaseModel):
    max_risk_per_trade_pct: float = 0.5
    max_position_pct: float = 10.0
    max_daily_loss_pct: float = 2.0
    max_peak_drawdown_pct: float = 10.0
    allow_fno: bool = False
    allow_leverage: bool = False
    max_orders_per_second: int = 5
    max_orders_per_day: int = 25
    max_data_age_seconds: int = 86400
    max_price_deviation_pct: float = 5.0
    auto_trip_on_error_count: int = 3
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
    enable_ai_veto: bool = True


class CostModelConfig(BaseModel):
    brokerage_pct: float = 0.0
    brokerage_flat_inr: float = 0.0
    stt_delivery_pct: float = 0.1
    exchange_txn_pct: float = 0.00325
    sebi_turnover_pct: float = 0.0001
    stamp_duty_buy_pct: float = 0.015
    gst_pct: float = 18.0
    slippage_bps: float = 10.0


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
            return RoleModelConfig(provider=self.default_provider, model=f"{self.default_provider}-default")
        return cfg

    def models_are_independent(self, role_a: str, role_b: str) -> bool:
        """True when two roles use distinct model identifiers (PDF Part 2 anti-groupthink rule)."""
        a = self.for_role(role_a)
        b = self.for_role(role_b)
        return a.model != b.model


class FirmConfig(BaseModel):
    root_dir: Path = Field(default_factory=find_project_root)
    firm: FirmSection = Field(default_factory=FirmSection)
    risk_limits: RiskLimitsConfig = Field(default_factory=RiskLimitsConfig)
    strategy: StrategyConfig = Field(default_factory=StrategyConfig)
    costs: CostModelConfig = Field(default_factory=CostModelConfig)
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
    def specs_path(self) -> Path:
        return self.resolve_path(self.firm.specs_dir)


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
    # Allow quick env override for LLM provider without editing YAML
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
        governance=GovernanceConfig.model_validate(firm_raw.get("governance", {})),
        models=models_cfg,
    )
