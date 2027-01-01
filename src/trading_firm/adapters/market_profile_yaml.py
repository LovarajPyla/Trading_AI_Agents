"""YAML adapter loading and validating MarketProfile definitions from config/markets/."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import yaml

from trading_firm.domain.market_profile import (
    MarketProfile,
    PriceBandMode,
    PriceBandRule,
    validate_market_profile,
)


def load_market_profile(path: Path) -> MarketProfile:
    """Load and validate a single MarketProfile YAML file."""
    raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Market profile at {path} must be a YAML mapping")
    band_raw = raw.get("price_band_rule") or {}
    if not isinstance(band_raw, dict):
        raise ValueError(f"price_band_rule in {path} must be a mapping")
    mode_str = str(band_raw.get("mode", "daily_pct"))
    if mode_str not in {"daily_pct", "luld", "none"}:
        raise ValueError(f"Invalid price_band_rule.mode '{mode_str}' in {path}")

    profile = MarketProfile(
        market_id=str(raw["market_id"]),
        country=str(raw["country"]),
        currency=str(raw["currency"]),
        timezone=str(raw["timezone"]),
        calendar_file=str(raw["calendar_file"]),
        session_open_local=str(raw["session_open_local"]),
        session_close_local=str(raw["session_close_local"]),
        tick_size=Decimal(str(raw["tick_size"])),
        lot_size=int(raw["lot_size"]),
        settlement_cycle=str(raw["settlement_cycle"]),
        allow_short_selling=bool(raw.get("allow_short_selling", False)),
        allow_derivatives=bool(raw.get("allow_derivatives", False)),
        price_band_rule=PriceBandRule(
            mode=cast(PriceBandMode, mode_str),
            default_band_pct=Decimal(str(band_raw.get("default_band_pct", "20.0"))),
            source=str(band_raw.get("source", "")),
        ),
        benchmark_index_id=str(raw["benchmark_index_id"]),
        constituent_source=str(raw.get("constituent_source", "")),
        data_providers=tuple(str(p) for p in raw.get("data_providers", ())),
        broker_bindings=tuple(str(b) for b in raw.get("broker_bindings", ())),
        max_orders_per_second=int(raw.get("max_orders_per_second", 5)),
        regulatory_notes=str(raw.get("regulatory_notes", "")),
        tax_notes=str(raw.get("tax_notes", "")),
    )
    return validate_market_profile(profile)


class YamlMarketProfileRepository:
    """Implements MarketProfilePort backed by config/markets/<market_id>.yaml."""

    def __init__(self, markets_dir: Path) -> None:
        self.markets_dir = Path(markets_dir)

    def get_profile(self, market_id: str) -> MarketProfile:
        filename = f"{market_id.strip().lower()}.yaml"
        path = self.markets_dir / filename
        if not path.exists():
            raise FileNotFoundError(f"Market profile '{market_id}' not found at {path}")
        return load_market_profile(path)
