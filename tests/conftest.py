"""Shared pytest fixture constructing an isolated temporary TradingFirm instance."""

from __future__ import annotations

from pathlib import Path
import shutil

import pytest

from trading_firm.agents.firm import TradingFirm
from trading_firm.config import load_config

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def firm(tmp_path: Path) -> TradingFirm:
    cfg = load_config(PROJECT_ROOT)
    # Isolate DB and kill switch file inside tmp_path per test
    cfg.firm.db_path = str(tmp_path / "firm.db")
    cfg.firm.kill_switch_file = str(tmp_path / "kill_switch.state")
    return TradingFirm(cfg)


@pytest.fixture
def tmp_project_specs(tmp_path: Path) -> Path:
    dst = tmp_path / "specs"
    shutil.copytree(PROJECT_ROOT / "specs", dst)
    return dst
