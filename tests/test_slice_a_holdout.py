"""TDD tests for sealed single-use HoldoutGuard and SqliteHoldoutRegistry (D2)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from trading_firm.adapters.audit_anchor_file import AppendOnlyFileAnchor
from trading_firm.adapters.audit_sqlite import SqliteAuditLog
from trading_firm.adapters.clock import FixedClock
from trading_firm.adapters.holdout_sqlite import SqliteHoldoutRegistry
from trading_firm.domain.holdout import (
    HoldoutAccessViolationError,
    HoldoutAlreadyUsedError,
    HoldoutGuard,
    HoldoutIntegrityError,
    HoldoutSplitConfig,
    HoldoutStatus,
    StrategyVersion,
    build_holdout_split,
    build_strategy_version,
)


def _make_holdout_stack(tmp_path: Path):
    clk = FixedClock(datetime(2026, 6, 15, 5, 0, tzinfo=UTC))
    anchor = AppendOnlyFileAnchor(tmp_path / "anc.jsonl")
    audit = SqliteAuditLog(
        db_path=tmp_path / "audit.db", signing_key=b"holdout-audit-key", clock=clk, anchor_port=anchor
    )
    registry = SqliteHoldoutRegistry(db_path=tmp_path / "holdout.db", clock=clk)
    split = build_holdout_split(date(2025, 9, 23))
    guard = HoldoutGuard(split)
    return clk, audit, registry, split, guard


def test_holdout_guard_blocks_reading_holdout_dates(tmp_path: Path) -> None:
    _, _, _, split, guard = _make_holdout_stack(tmp_path)
    assert isinstance(split, HoldoutSplitConfig)
    assert len(split.config_hash) == 64

    # Strictly before split date passes
    guard.assert_in_sample_dates(["2025-09-20", "2025-09-22"])
    # On or after split date MUST raise
    with pytest.raises(HoldoutAccessViolationError):
        guard.assert_in_sample_dates(["2025-09-22", "2025-09-23"])
    with pytest.raises(HoldoutAccessViolationError):
        guard.assert_in_sample_dates(["2026-01-05"])


def test_single_use_holdout_sealing_burn_and_tamper_detection(tmp_path: Path) -> None:
    clk, audit, registry, split, _ = _make_holdout_stack(tmp_path)
    v1: StrategyVersion = build_strategy_version(
        lineage_family_id="nifty100_mom",
        code_hash="code_v1",
        params={"top_n": 12, "lookback": 252},
        data_snapshot_hash="snap_001",
        holdout_split=split,
    )
    sample_result = {"total_return_pct": "2.60", "total_costs_inr": "9336.12", "checksum": "abc123"}

    # First holdout evaluation succeeds & writes sealed record + signed audit event
    rec1 = registry.record_evaluation(v1, sample_result, audit_log=audit)
    assert rec1.status == HoldoutStatus.SEALED_USED
    assert rec1.contaminated is False
    assert rec1.evaluated_at == clk.now_utc()
    assert audit.verify_integrity().ok is True

    # Second attempt for SAME strategy_version_hash MUST be refused
    with pytest.raises(HoldoutAlreadyUsedError):
        registry.record_evaluation(v1, sample_result, audit_log=audit)

    # Changing a parameter under SAME lineage_family_id after look marks it BURNED / CONTAMINATED
    v2 = build_strategy_version(
        lineage_family_id="nifty100_mom",
        code_hash="code_v1",
        params={"top_n": 10, "lookback": 252},  # Tuned after seeing holdout!
        data_snapshot_hash="snap_001",
        holdout_split=split,
    )
    rec2 = registry.record_evaluation(v2, {"total_return_pct": "4.10"}, audit_log=audit)
    assert rec2.status == HoldoutStatus.BURNED_LINEAGE
    assert rec2.contaminated is True
    assert registry.lineage_status("nifty100_mom", split.config_hash) == HoldoutStatus.BURNED_LINEAGE

    # Tampering with stored result_json triggers HoldoutIntegrityError
    conn = sqlite3.connect(str(tmp_path / "holdout.db"))
    conn.execute("UPDATE holdout_evaluations SET result_json = '{\"total_return_pct\":\"99.99\"}'")
    conn.commit()
    conn.close()
    with pytest.raises(HoldoutIntegrityError):
        registry.get_evaluation(v1.strategy_version_hash)

    # Exact Decimal preserved on read-back when untampered (fresh instance)
    r2 = SqliteHoldoutRegistry(db_path=tmp_path / "holdout2.db", clock=clk)
    rec_d = r2.record_evaluation(v1, {"cost_inr": str(Decimal("1234.5678"))}, audit_log=audit)
    loaded = r2.get_evaluation(v1.strategy_version_hash)
    assert loaded is not None and Decimal(loaded.result["cost_inr"]) == Decimal("1234.5678")
    assert loaded.result_checksum == rec_d.result_checksum
