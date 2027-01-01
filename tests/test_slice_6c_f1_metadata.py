"""Slice 6c TDD regression tests for F1 (adjusted_prices_meta strict enforcement)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from trading_firm.adapters.clock import FixedClock
from trading_firm.agents.firm import TradingFirm
from trading_firm.config import load_config
from trading_firm.domain.corporate_actions import (
    DIVIDENDS_EXCLUDED_METHOD,
    TOTAL_RETURN_METHOD,
    ActionCoverageRecord,
    CorporateActionCoverageError,
    RawBar,
    adjust_prices_strict,
    compute_actions_inputs_hash,
    compute_raw_inputs_hash,
)
from trading_firm.domain.market_data import DataProvenance, OhlcvBar, compute_bars_hash
from trading_firm.domain.membership import VerifiedConstituentInterval

PROJECT_ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)


def _setup_ready_firm(tmp_path: Path) -> tuple[TradingFirm, list[OhlcvBar], list[RawBar], date, date]:
    cfg = load_config(PROJECT_ROOT)
    cfg.firm.db_path = str(tmp_path / "f1.db")
    cfg.firm.kill_switch_file = str(tmp_path / "f1.ks")
    cfg.firm.audit_anchor_file = str(tmp_path / "f1.anc")
    cfg.firm.allow_dev_self_sign = True
    days: list[date] = []
    cur = date(2026, 1, 1)
    while len(days) < 10:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    bars = [
        OhlcvBar(d, "TCS", Decimal(100 + i), Decimal(102 + i), Decimal(99 + i), Decimal(100 + i), 1000, "INE467B01029")
        for i, d in enumerate(days)
    ]
    raw_bars = [
        RawBar(b.trade_date, b.symbol, b.open, b.high, b.low, b.close, b.volume, b.isin)
        for b in bars
    ]
    firm = TradingFirm(cfg, clock=FixedClock(T0))
    bench = pd.Series([100.0 + i for i in range(len(days))], index=[d.isoformat() for d in days])
    firm.data_store.load_ohlcv_bars(
        bars,
        DataProvenance(
            "nse_udiff_bhavcopy",
            "https://nsearchives.nseindia.com/content/cm/",
            T0,
            "raw_unadjusted_eod",
            "official",
            compute_bars_hash(bars),
            True,
            False,
        ),
        benchmark=bench,
    )
    firm.data_store.save_verified_membership(
        [VerifiedConstituentInterval("TCS", days[0], days[-1], "IT", "INE467B01029", "pdfsha", "owner")],
        file_hash="memh",
        source_name="csv",
        updated_at=T0,
    )
    adj_res = adjust_prices_strict(raw_bars, [], include_dividends=False)
    firm.data_store.save_corporate_actions(
        [],
        [ActionCoverageRecord("TCS", days[0], days[-1], 0, "nse_corporate_actions_api", T0, "cah")],
        file_hash="cah",
        source_name="nse_corporate_actions_api",
        adjustment_method=adj_res.adjustment_method,
        updated_at=T0,
    )
    firm.data_store.save_adjusted_bars(
        adj_res.adjusted_bars,
        raw_input_hash=compute_raw_inputs_hash(raw_bars),
        actions_input_hash=compute_actions_inputs_hash([]),
        adjustment_method=adj_res.adjustment_method,
        updated_at=T0,
    )
    return firm, bars, raw_bars, days[0], days[-1]


def test_f1_save_adjusted_bars_rejects_missing_metadata(tmp_path: Path) -> None:
    firm, _, raw_bars, _, _ = _setup_ready_firm(tmp_path)
    adj = adjust_prices_strict(raw_bars, [], include_dividends=False).adjusted_bars
    with pytest.raises(ValueError, match="raw_input_hash|metadata"):
        firm.data_store.save_adjusted_bars(adj)
    with pytest.raises(ValueError, match="actions_input_hash|metadata"):
        firm.data_store.save_adjusted_bars(
            adj,
            raw_input_hash="abc",
            actions_input_hash="",
            adjustment_method=DIVIDENDS_EXCLUDED_METHOD,
        )
    with pytest.raises(ValueError, match="adjustment_method|metadata"):
        firm.data_store.save_adjusted_bars(
            adj,
            raw_input_hash="abc",
            actions_input_hash="def",
            adjustment_method="",
        )


def test_f1_gate_rejects_deleted_meta_and_altered_hashes_and_method(tmp_path: Path) -> None:
    firm, _, raw_bars, _, _ = _setup_ready_firm(tmp_path)
    # Baseline passes
    firm._enforce_slice6_data_gates(context="backtest")

    # 1. Deleted adjusted_prices_meta row MUST fail closed
    with sqlite3.connect(str(firm.config.db_file)) as conn:
        conn.execute("DELETE FROM adjusted_prices_meta")
    with pytest.raises(CorporateActionCoverageError, match="metadata missing|adjusted_prices_meta"):
        firm._enforce_slice6_data_gates(context="backtest")

    # Restore valid metadata
    raw_h = compute_raw_inputs_hash(raw_bars)
    act_h = compute_actions_inputs_hash([])
    adj = adjust_prices_strict(raw_bars, [], include_dividends=False).adjusted_bars
    firm.data_store.save_adjusted_bars(
        adj,
        raw_input_hash=raw_h,
        actions_input_hash=act_h,
        adjustment_method=DIVIDENDS_EXCLUDED_METHOD,
        updated_at=T0,
    )
    firm._enforce_slice6_data_gates(context="backtest")

    # 2. Altered raw_input_hash MUST fail
    with sqlite3.connect(str(firm.config.db_file)) as conn:
        conn.execute("UPDATE adjusted_prices_meta SET raw_input_hash = 'tampered_raw' WHERE id = 1")
    with pytest.raises(CorporateActionCoverageError, match="hash mismatch"):
        firm._enforce_slice6_data_gates(context="backtest")

    # 3. Altered actions_input_hash MUST fail
    with sqlite3.connect(str(firm.config.db_file)) as conn:
        conn.execute(
            "UPDATE adjusted_prices_meta SET raw_input_hash = ?, actions_input_hash = 'tampered_act' WHERE id = 1",
            (raw_h,),
        )
    with pytest.raises(CorporateActionCoverageError, match="hash mismatch"):
        firm._enforce_slice6_data_gates(context="backtest")

    # 4. Altered adjustment_method MUST fail (mismatch vs corporate_actions_meta and config)
    with sqlite3.connect(str(firm.config.db_file)) as conn:
        conn.execute(
            "UPDATE adjusted_prices_meta SET actions_input_hash = ?, adjustment_method = ? WHERE id = 1",
            (act_h, TOTAL_RETURN_METHOD),
        )
    with pytest.raises(CorporateActionCoverageError, match="adjustment_method|method mismatch"):
        firm._enforce_slice6_data_gates(context="backtest")

    # 5. Blank adjustment_method in adjusted_prices_meta MUST fail
    with sqlite3.connect(str(firm.config.db_file)) as conn:
        conn.execute("UPDATE adjusted_prices_meta SET adjustment_method = '' WHERE id = 1")
    with pytest.raises(CorporateActionCoverageError, match="adjustment_method|metadata"):
        firm._enforce_slice6_data_gates(context="backtest")
