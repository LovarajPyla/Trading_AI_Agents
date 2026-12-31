"""YAML adapter loading versioned exchange trading calendars into MarketCalendar."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import yaml

from trading_firm.domain.calendar import MarketCalendar


def load_market_calendar(path: Path) -> MarketCalendar:
    """Load and parse a versioned exchange calendar YAML file."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    holidays = frozenset(date.fromisoformat(str(d)) for d in data.get("holidays", []))
    early_closes = {
        date.fromisoformat(str(k)): str(v)
        for k, v in (data.get("early_closes") or {}).items()
    }
    return MarketCalendar(
        market_id=str(data["market_id"]),
        timezone_name=str(data["timezone"]),
        regular_open=str(data["regular_open"]),
        regular_close=str(data["regular_close"]),
        coverage_start=date.fromisoformat(str(data["coverage_start"])),
        coverage_end=date.fromisoformat(str(data["coverage_end"])),
        holidays=holidays,
        early_closes=early_closes,
        source_note=str(data.get("source_note", "")),
        verify_before_live=bool(data.get("verify_before_live", True)),
    )
