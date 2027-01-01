"""Shared pytest fixture constructing an isolated temporary TradingFirm instance."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.fixtures.synthetic_market_data import seed_fixture_store
from trading_firm.adapters.clock import FixedClock
from trading_firm.agents.firm import TradingFirm
from trading_firm.config import load_config

PROJECT_ROOT = Path(__file__).resolve().parents[1]
# Matches the latest bar date of the test fixture dataset (2026-06-12, post-NSE-close 15:45 IST)
TEST_FRESH_NOW_UTC = datetime(2026, 6, 12, 10, 15, tzinfo=UTC)


@pytest.fixture
def firm(tmp_path: Path) -> TradingFirm:
    cfg = load_config(PROJECT_ROOT)
    # Isolate DB, kill switch file, and audit anchor inside tmp_path per test
    cfg.firm.db_path = str(tmp_path / "firm.db")
    cfg.firm.kill_switch_file = str(tmp_path / "kill_switch.state")
    cfg.firm.audit_anchor_file = str(tmp_path / "audit_anchors.jsonl")
    # Explicit paper-only opt-in for E2E fixtures (default in config/firm.yaml is False!)
    cfg.firm.allow_dev_self_sign = True
    seed_fixture_store(cfg.firm.db_path)
    return TradingFirm(cfg, clock=FixedClock(TEST_FRESH_NOW_UTC), enforce_non_synthetic=False)


@pytest.fixture
def tmp_project_specs(tmp_path: Path) -> Path:
    dst = tmp_path / "specs"
    shutil.copytree(PROJECT_ROOT / "specs", dst)
    return dst
