"""Pure-stdlib MarketProfile value object enabling multi-market support without changing domain/.

Zero third-party imports, zero I/O, zero wall-clock calls, zero country-specific hard-coding.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

PriceBandMode = Literal["daily_pct", "luld", "none"]


@dataclass(frozen=True)
class PriceBandRule:
    """Exchange price-band / circuit-breaker rule attached to a MarketProfile."""

    mode: PriceBandMode
    default_band_pct: Decimal
    source: str


@dataclass(frozen=True)
class MarketProfile:
    """Complete exchange/market configuration loaded from config/markets/<market_id>.yaml."""

    market_id: str
    country: str
    currency: str
    timezone: str
    calendar_file: str
    session_open_local: str
    session_close_local: str
    tick_size: Decimal
    lot_size: int
    settlement_cycle: str
    allow_short_selling: bool
    allow_derivatives: bool
    price_band_rule: PriceBandRule
    benchmark_index_id: str
    constituent_source: str
    data_providers: tuple[str, ...]
    broker_bindings: tuple[str, ...]
    max_orders_per_second: int
    regulatory_notes: str
    tax_notes: str = ""


def validate_market_profile(profile: MarketProfile) -> MarketProfile:
    """Validate structural invariants of a MarketProfile; raise ValueError on misconfiguration."""
    if not profile.market_id.strip():
        raise ValueError("market_id must be non-empty")
    if len(profile.country) != 2 or not profile.country.isupper():
        raise ValueError("country must be a 2-letter uppercase ISO 3166-1 code")
    if len(profile.currency) != 3 or not profile.currency.isupper():
        raise ValueError("currency must be a 3-letter uppercase ISO 4217 code")
    if not profile.timezone.strip():
        raise ValueError("timezone must be a valid non-empty IANA timezone identifier")
    if profile.tick_size <= Decimal("0"):
        raise ValueError("tick_size must be positive")
    if profile.lot_size < 1:
        raise ValueError("lot_size must be >= 1")
    if profile.max_orders_per_second < 1:
        raise ValueError("max_orders_per_second must be >= 1")
    if profile.price_band_rule.default_band_pct < Decimal("0"):
        raise ValueError("price_band_rule.default_band_pct must be non-negative")
    if not profile.benchmark_index_id.strip():
        raise ValueError("benchmark_index_id must be non-empty")
    if not profile.data_providers:
        raise ValueError("data_providers must declare at least one provider")
    if not profile.broker_bindings:
        raise ValueError("broker_bindings must declare at least one broker binding")
    return profile
