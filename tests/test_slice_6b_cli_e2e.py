"""Slice 6b end-to-end TDD regression tests reproducing PR #9 review findings R1-R4.

These tests drive the REAL CLI ``trading-firm data import-actions`` path and
``TradingFirm.run_backtest`` / ``_enforce_slice6_data_gates`` — never bypassing
ISIN propagation, coverage manifests, exact Decimal raw OHLCV, or derived
adjusted_prices freshness checks.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from trading_firm.adapters.clock import FixedClock
from trading_firm.adapters.nse_bhavcopy import parse_udiff_bhavcopy_csv
from trading_firm.agents.firm import TradingFirm
from trading_firm.cli.main import app
from trading_firm.config import load_config
from trading_firm.domain.corporate_actions import (
    CorporateActionCoverageError,
    CorporateActionDataError,
    CorporateActionRecord,
    CorporateActionType,
    RawBar,
    adjust_prices_strict,
)
from trading_firm.domain.market_data import DataProvenance, compute_bars_hash

PROJECT_ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)


def _trading_days(count: int, start: date = date(2024, 1, 1)) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _make_udiff_csv(rows: list[tuple[date, str, str, Decimal, Decimal, Decimal, Decimal, int]]) -> str:
    header = "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,OpnPric,HghPric,LwPric,ClsPric,TtlTradgVol"
    lines = [header]
    for d, isin, sym, o, h, lo, c, v in rows:
        lines.append(
            f"{d.isoformat()},{d.isoformat()},CM,NSE,STK,1,{isin},{sym},EQ,{o},{h},{lo},{c},{v}"
        )
    return "\n".join(lines) + "\n"


def _setup_workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "config" / "calendars").mkdir(parents=True)
    (root / "data").mkdir(parents=True)
    for name in ("firm.yaml", "models.yaml"):
        src = PROJECT_ROOT / "config" / name
        if src.exists():
            text = src.read_text(encoding="utf-8")
            if name == "firm.yaml":
                # Keep holdout_start aligned with 420-day fixture (day 340 ~ 2025-04-21)
                text = text.replace("holdout_start: 2025-09-23", "holdout_start: 2025-04-21")
                text = text.replace(
                    "live_acknowledged: false",
                    "live_acknowledged: false\n  allow_dev_self_sign: true",
                )
            (root / "config" / name).write_text(text, encoding="utf-8")
    cal_src = PROJECT_ROOT / "config" / "calendars" / "nse_eq.yaml"
    cal_text = cal_src.read_text(encoding="utf-8").replace(
        'coverage_start: "2026-01-01"', 'coverage_start: "2024-01-01"'
    )
    (root / "config" / "calendars" / "nse_eq.yaml").write_text(cal_text, encoding="utf-8")
    return root


def _write_membership_csv(path: Path, symbol: str, isin: str, start: date, end: date) -> Path:
    path.write_text(
        "symbol,start_date,end_date,sector,isin,source_pdf_hash,reviewed_by\n"
        f"{symbol},{start.isoformat()},{end.isoformat()},Test,{isin},pdfsha256verified,owner\n",
        encoding="utf-8",
    )
    return path


def _write_manifest(
    path: Path,
    *,
    symbols: list[str],
    start: date,
    end: date,
    source: str = "operator_csv:manual_review",
    retrieved_at: str = "2026-12-31T10:00:00+00:00",
    source_hash: str = "abc123manifest",
) -> Path:
    path.write_text(
        json.dumps(
            {
                "source": source,
                "retrieved_at": retrieved_at,
                "symbols": symbols,
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "source_hash": source_hash,
            }
        ),
        encoding="utf-8",
    )
    return path


def test_r1_cli_import_actions_applies_split_with_isin_and_matches_reference(tmp_path: Path) -> None:
    """R1: 1:10 split where action has ISIN MUST adjust bars and match clean no-split reference."""
    runner = CliRunner()
    days = _trading_days(420)
    split_day = days[260]

    # Case A: Clean no-split reference
    root_ref = _setup_workspace(tmp_path / "ref")
    px_c = Decimal("100")
    ref_rows = []
    for d in days:
        px_c = (px_c * Decimal("1.0015")).quantize(Decimal("0.01"))
        ref_rows.append((d, "INE001A01010", "SPLITCO", px_c, px_c, px_c, px_c, 1_000_000))
    ref_bars = parse_udiff_bhavcopy_csv(_make_udiff_csv(ref_rows))
    assert ref_bars[0].isin == "INE001A01010"  # F1: UDiFF ISIN parsed into OhlcvBar

    cfg_ref = load_config(root_ref)
    cfg_ref.strategy.holdout_start = days[340]
    firm_ref = TradingFirm(cfg_ref, clock=FixedClock(T0))
    bench = pd.Series([100.0] * len(days), index=[d.isoformat() for d in days])
    firm_ref.data_store.load_ohlcv_bars(
        ref_bars,
        DataProvenance("nse_udiff_bhavcopy", "https://nsearchives.nseindia.com/content/cm/", T0, "raw_unadjusted_eod", "official", compute_bars_hash(ref_bars), True, False),
        benchmark=bench,
    )
    mem_ref = _write_membership_csv(tmp_path / "mem_ref.csv", "SPLITCO", "INE001A01010", days[0], days[-1])
    res_mr = runner.invoke(app, ["data", "import-membership", "--csv", str(mem_ref), "--root", str(root_ref)])
    assert res_mr.exit_code == 0, res_mr.output
    empty_ca = tmp_path / "empty_ca.csv"
    empty_ca.write_text("symbol,isin,action_type,ex_date,record_date,ratio_num,ratio_den,subscription_price,cash_amount,new_symbol,new_isin,note\n", encoding="utf-8")
    man_ref = _write_manifest(tmp_path / "man_ref.json", symbols=["SPLITCO"], start=days[0], end=days[-1])
    res_ar = runner.invoke(
        app,
        ["data", "import-actions", "--csv", str(empty_ca), "--manifest", str(man_ref), "--root", str(root_ref)],
    )
    assert res_ar.exit_code == 0, res_ar.output
    ret_ref = TradingFirm(load_config(root_ref), clock=FixedClock(T0)).run_backtest(in_sample_only=True).full_period.total_return_pct

    # Case C: Same economics WITH a 10:1 split, bars loaded WITHOUT isin (simulating pre-F1 raw rows)
    root_split = _setup_workspace(tmp_path / "split")
    px_s = Decimal("1000")
    split_rows = []
    for d in days:
        if d == split_day:
            px_s = px_s / Decimal("10")
        px_s = (px_s * Decimal("1.0015")).quantize(Decimal("0.01"))
        split_rows.append((d, "", "SPLITCO", px_s, px_s, px_s, px_s, 100_000 if d < split_day else 1_000_000))
    split_bars = parse_udiff_bhavcopy_csv(_make_udiff_csv(split_rows))
    assert split_bars[0].isin == ""
    cfg_s = load_config(root_split)
    cfg_s.strategy.holdout_start = days[340]
    firm_s = TradingFirm(cfg_s, clock=FixedClock(T0))
    firm_s.data_store.load_ohlcv_bars(
        split_bars,
        DataProvenance("nse_udiff_bhavcopy", "https://nsearchives.nseindia.com/content/cm/", T0, "raw_unadjusted_eod", "official", compute_bars_hash(split_bars), True, False),
        benchmark=bench,
    )
    mem_s = _write_membership_csv(tmp_path / "mem_s.csv", "SPLITCO", "INE001A01010", days[0], days[-1])
    assert runner.invoke(app, ["data", "import-membership", "--csv", str(mem_s), "--root", str(root_split)]).exit_code == 0
    ca_s = tmp_path / "split_ca.csv"
    ca_s.write_text(
        "symbol,isin,action_type,ex_date,record_date,ratio_num,ratio_den,subscription_price,cash_amount,new_symbol,new_isin,note\n"
        f"SPLITCO,INE001A01010,SPLIT,{split_day.isoformat()},{split_day.isoformat()},10,1,,0,,,10:1 split\n",
        encoding="utf-8",
    )
    man_s = _write_manifest(tmp_path / "man_s.json", symbols=["SPLITCO"], start=days[0], end=days[-1])
    res_as = runner.invoke(
        app,
        ["data", "import-actions", "--csv", str(ca_s), "--manifest", str(man_s), "--root", str(root_split)],
    )
    assert res_as.exit_code == 0, res_as.output
    ret_split = TradingFirm(load_config(root_split), clock=FixedClock(T0)).run_backtest(in_sample_only=True).full_period.total_return_pct
    assert abs(ret_split - ret_ref) <= 0.1, f"R1 regression: split={ret_split}% vs clean_ref={ret_ref}%"


def test_r1_orphan_action_raises_instead_of_silently_ignoring() -> None:
    """F1: An action whose symbol/ISIN matches no bars in its date range MUST raise."""
    bars = [
        RawBar(date(2026, 1, 2), "REALCO", Decimal("100"), Decimal("100"), Decimal("100"), Decimal("100"), 1000, "INE999A01010"),
        RawBar(date(2026, 1, 5), "REALCO", Decimal("101"), Decimal("101"), Decimal("101"), Decimal("101"), 1000, "INE999A01010"),
    ]
    orphan = CorporateActionRecord(
        symbol="GHOSTCO",
        isin="INE000GHOST1",
        action_type=CorporateActionType.SPLIT,
        ex_date=date(2026, 1, 5),
        ratio_num=Decimal("2"),
        ratio_den=Decimal("1"),
    )
    with pytest.raises(CorporateActionDataError, match="(?i)orphan"):
        adjust_prices_strict(bars, [orphan])
    out_of_range = CorporateActionRecord(
        symbol="REALCO",
        isin="INE999A01010",
        action_type=CorporateActionType.SPLIT,
        ex_date=date(2025, 1, 5),
        ratio_num=Decimal("2"),
        ratio_den=Decimal("1"),
    )
    with pytest.raises(CorporateActionDataError, match="(?i)outside bar date range"):
        adjust_prices_strict(bars, [out_of_range])


def test_r2_empty_actions_csv_cannot_self_certify_or_bypass_jump_gate(tmp_path: Path) -> None:
    """R2/F2: Empty CSV without manifest fails CLI; empty CSV WITH manifest still hits jump gate."""
    runner = CliRunner()
    days = _trading_days(220)
    split_day = days[120]
    root = _setup_workspace(tmp_path / "ws")

    px = Decimal("1000")
    rows = []
    for d in days:
        if d == split_day:
            px = px / Decimal("10")
        px = (px * Decimal("1.0015")).quantize(Decimal("0.01"))
        rows.append((d, "INE001A01010", "SPLITCO", px, px, px, px, 100_000))
    bars = parse_udiff_bhavcopy_csv(_make_udiff_csv(rows))
    cfg = load_config(root)
    cfg.strategy.holdout_start = days[180]
    firm = TradingFirm(cfg, clock=FixedClock(T0))
    bench = pd.Series([100.0] * len(days), index=[d.isoformat() for d in days])
    firm.data_store.load_ohlcv_bars(
        bars,
        DataProvenance("nse_udiff_bhavcopy", "https://nsearchives.nseindia.com/content/cm/", T0, "raw_unadjusted_eod", "official", compute_bars_hash(bars), True, False),
        benchmark=bench,
    )
    mem = _write_membership_csv(tmp_path / "mem.csv", "SPLITCO", "INE001A01010", days[0], days[-1])
    assert runner.invoke(app, ["data", "import-membership", "--csv", str(mem), "--root", str(root)]).exit_code == 0

    empty_ca = tmp_path / "empty.csv"
    empty_ca.write_text(
        "symbol,isin,action_type,ex_date,record_date,ratio_num,ratio_den,subscription_price,cash_amount,new_symbol,new_isin,note\n",
        encoding="utf-8",
    )
    # Without manifest: CLI MUST refuse self-declared --start/--end coverage!
    res_no_manifest = runner.invoke(
        app,
        ["data", "import-actions", "--csv", str(empty_ca), "--root", str(root)],
    )
    assert res_no_manifest.exit_code != 0

    # Even WITH a manifest attesting 0 rows were queried, the unexplained split jump MUST refuse backtest!
    manifest = _write_manifest(tmp_path / "man.json", symbols=["SPLITCO"], start=days[0], end=days[-1])
    res_with_manifest = runner.invoke(
        app,
        ["data", "import-actions", "--csv", str(empty_ca), "--manifest", str(manifest), "--root", str(root)],
    )
    assert res_with_manifest.exit_code != 0  # CLI fails on unresolved unexplained jump
    firm_after = TradingFirm(load_config(root), clock=FixedClock(T0))
    with pytest.raises(CorporateActionDataError, match="unexplained jump"):
        firm_after.run_backtest(in_sample_only=True)


def test_r3_appending_raw_bars_keeps_adjusted_derived_and_detects_staleness(tmp_path: Path) -> None:
    """R3/F3: Appending later raw bars recomputes adjusted_prices so max dates always match."""
    runner = CliRunner()
    days = _trading_days(220)
    root = _setup_workspace(tmp_path / "ws")

    init_rows = [
        (d, "INE002A01018", "RELIANCE", Decimal(1000 + i), Decimal(1005 + i), Decimal(995 + i), Decimal(1000 + i), 50000)
        for i, d in enumerate(days[:200])
    ]
    init_bars = parse_udiff_bhavcopy_csv(_make_udiff_csv(init_rows))
    cfg = load_config(root)
    cfg.strategy.holdout_start = days[180]
    firm = TradingFirm(cfg, clock=FixedClock(T0))
    bench = pd.Series([100.0 + i * 0.1 for i in range(len(days))], index=[d.isoformat() for d in days])
    firm.data_store.load_ohlcv_bars(
        init_bars,
        DataProvenance("nse_udiff_bhavcopy", "https://nsearchives.nseindia.com/content/cm/", T0, "raw_unadjusted_eod", "official", compute_bars_hash(init_bars), True, False),
        benchmark=bench,
    )
    mem = _write_membership_csv(tmp_path / "mem.csv", "RELIANCE", "INE002A01018", days[0], days[-1])
    assert runner.invoke(app, ["data", "import-membership", "--csv", str(mem), "--root", str(root)]).exit_code == 0

    empty_ca = tmp_path / "ca.csv"
    empty_ca.write_text("symbol,isin,action_type,ex_date,record_date,ratio_num,ratio_den,subscription_price,cash_amount,new_symbol,new_isin,note\n", encoding="utf-8")
    man = _write_manifest(tmp_path / "man.json", symbols=["RELIANCE"], start=days[0], end=days[-1])
    assert runner.invoke(app, ["data", "import-actions", "--csv", str(empty_ca), "--manifest", str(man), "--root", str(root)]).exit_code == 0

    # Append 20 later trading days via load_ohlcv_bars (R3!)
    later_rows = [
        (d, "INE002A01018", "RELIANCE", Decimal(1200 + i), Decimal(1205 + i), Decimal(1195 + i), Decimal(1200 + i), 50000)
        for i, d in enumerate(days[200:])
    ]
    later_bars = parse_udiff_bhavcopy_csv(_make_udiff_csv(later_rows))
    firm2 = TradingFirm(load_config(root), clock=FixedClock(T0))
    firm2.data_store.load_ohlcv_bars(
        later_bars,
        DataProvenance("nse_udiff_bhavcopy", "https://nsearchives.nseindia.com/content/cm/", T0, "raw_unadjusted_eod", "official", compute_bars_hash(init_bars + later_bars), True, False),
    )
    raw_df = firm2.data_store.get_close_matrix()
    adj_df = firm2.data_store.get_adjusted_close_matrix()
    assert str(adj_df.index[-1]) == str(raw_df.index[-1]) == days[-1].isoformat()

    # Tampering with adjusted_prices input hash metadata MUST cause gate refusal (F3)
    with firm2.data_store._connect() as conn:
        conn.execute("UPDATE adjusted_prices_meta SET raw_input_hash = 'tampered' WHERE id = 1")
    with pytest.raises(CorporateActionCoverageError, match="hash mismatch|stale"):
        firm2._enforce_slice6_data_gates(context="backtest")


def test_r4_import_actions_uses_real_raw_open_and_exact_decimal(tmp_path: Path) -> None:
    """R4/F4: Ex-date check runs on real raw open (NOT close) and preserves >4dp exact Decimal."""
    runner = CliRunner()
    root = _setup_workspace(tmp_path / "ws")
    d1, d2 = date(2026, 5, 4), date(2026, 5, 5)
    # Prev close = 1000.12345 (>4dp!). Ex-date REAL open = 100.01235 (matches 10:1 split!),
    # Ex-date close = 125.00 (+25% intraday rally on ex-date!).
    # Under old R4 (open=close=125), ex_open/prev_close = 0.125 -> FALSE factor mismatch!
    rows = [
        (d1, "INE004A01011", "REALOPEN", Decimal("995.12345"), Decimal("1005.12345"), Decimal("990.12345"), Decimal("1000.12345"), 100_000),
        (d2, "INE004A01011", "REALOPEN", Decimal("100.01235"), Decimal("126.00000"), Decimal("99.50000"), Decimal("125.00000"), 1_000_000),
    ]
    bars = parse_udiff_bhavcopy_csv(_make_udiff_csv(rows))
    firm = TradingFirm(load_config(root), clock=FixedClock(T0))
    firm.data_store.load_ohlcv_bars(
        bars,
        DataProvenance("nse_udiff_bhavcopy", "https://nsearchives.nseindia.com/content/cm/", T0, "raw_unadjusted_eod", "official", compute_bars_hash(bars), True, False),
    )
    # Exact Decimal preserved through store read path (F4)
    stored_raw = firm.data_store.get_raw_ohlcv_bars()
    assert stored_raw[0].close == Decimal("1000.12345")
    assert stored_raw[1].open == Decimal("100.01235")
    assert stored_raw[1].volume == 1_000_000
    assert stored_raw[1].isin == "INE004A01011"

    ca = tmp_path / "ca.csv"
    ca.write_text(
        "symbol,isin,action_type,ex_date,record_date,ratio_num,ratio_den,subscription_price,cash_amount,new_symbol,new_isin,note\n"
        f"REALOPEN,INE004A01011,SPLIT,{d2.isoformat()},{d2.isoformat()},10,1,,0,,,10:1 split\n",
        encoding="utf-8",
    )
    man = _write_manifest(tmp_path / "man.json", symbols=["REALOPEN"], start=d1, end=d2)
    res = runner.invoke(app, ["data", "import-actions", "--csv", str(ca), "--manifest", str(man), "--root", str(root)])
    # Must NOT exclude REALOPEN (because real ex-date open=100.01235 matches 10:1 split!)
    assert "Excluded symbols: none" in res.output, res.output


def test_f5_action_coverage_scoped_to_index_members_only(tmp_path: Path) -> None:
    """F5: Action coverage is required only for PIT index members over the backtest range."""
    runner = CliRunner()
    days = _trading_days(220)
    root = _setup_workspace(tmp_path / "ws")

    rows = []
    for i, d in enumerate(days):
        rows.append((d, "INE002A01018", "MEMBERCO", Decimal(1000 + i), Decimal(1005 + i), Decimal(995 + i), Decimal(1000 + i), 50000))
        # Extra non-member symbol in prices table with NO action coverage
        rows.append((d, "INE999A01019", "NONMEMBER", Decimal(500 + i), Decimal(505 + i), Decimal(495 + i), Decimal(500 + i), 10000))
    bars = parse_udiff_bhavcopy_csv(_make_udiff_csv(rows))
    cfg = load_config(root)
    cfg.strategy.holdout_start = days[180]
    firm = TradingFirm(cfg, clock=FixedClock(T0))
    bench = pd.Series([100.0 + i * 0.1 for i in range(len(days))], index=[d.isoformat() for d in days])
    firm.data_store.load_ohlcv_bars(
        bars,
        DataProvenance("nse_udiff_bhavcopy", "https://nsearchives.nseindia.com/content/cm/", T0, "raw_unadjusted_eod", "official", compute_bars_hash(bars), True, False),
        benchmark=bench,
    )
    mem = _write_membership_csv(tmp_path / "mem.csv", "MEMBERCO", "INE002A01018", days[0], days[-1])
    assert runner.invoke(app, ["data", "import-membership", "--csv", str(mem), "--root", str(root)]).exit_code == 0
    empty_ca = tmp_path / "ca.csv"
    empty_ca.write_text("symbol,isin,action_type,ex_date,record_date,ratio_num,ratio_den,subscription_price,cash_amount,new_symbol,new_isin,note\n", encoding="utf-8")
    # Manifest covers ONLY MEMBERCO — NOT NONMEMBER!
    man = _write_manifest(tmp_path / "man.json", symbols=["MEMBERCO"], start=days[0], end=days[-1])
    assert runner.invoke(app, ["data", "import-actions", "--csv", str(empty_ca), "--manifest", str(man), "--root", str(root)]).exit_code == 0
    rep = TradingFirm(load_config(root), clock=FixedClock(T0)).run_backtest(in_sample_only=True)
    assert rep.data_is_official is True


def test_f2_signed_jump_waiver_allows_reviewed_jump(tmp_path: Path) -> None:
    """F2: An unresolved jump blocks backtest unless a signed, audited review waiver exists."""
    runner = CliRunner()
    days = _trading_days(220)
    jump_day = days[120]
    root = _setup_workspace(tmp_path / "ws")

    rows = []
    for _i, d in enumerate(days):
        px = Decimal("100") if d < jump_day else Decimal("145")  # +45% genuine news jump
        rows.append((d, "INE005A01012", "JUMPCO", px, px, px, px, 50000))
    bars = parse_udiff_bhavcopy_csv(_make_udiff_csv(rows))
    cfg = load_config(root)
    cfg.strategy.holdout_start = days[180]
    firm = TradingFirm(cfg, clock=FixedClock(T0))
    bench = pd.Series([100.0 + i * 0.1 for i in range(len(days))], index=[d.isoformat() for d in days])
    firm.data_store.load_ohlcv_bars(
        bars,
        DataProvenance("nse_udiff_bhavcopy", "https://nsearchives.nseindia.com/content/cm/", T0, "raw_unadjusted_eod", "official", compute_bars_hash(bars), True, False),
        benchmark=bench,
    )
    mem = _write_membership_csv(tmp_path / "mem.csv", "JUMPCO", "INE005A01012", days[0], days[-1])
    assert runner.invoke(app, ["data", "import-membership", "--csv", str(mem), "--root", str(root)]).exit_code == 0
    empty_ca = tmp_path / "ca.csv"
    empty_ca.write_text("symbol,isin,action_type,ex_date,record_date,ratio_num,ratio_den,subscription_price,cash_amount,new_symbol,new_isin,note\n", encoding="utf-8")
    man = _write_manifest(tmp_path / "man.json", symbols=["JUMPCO"], start=days[0], end=days[-1])
    runner.invoke(app, ["data", "import-actions", "--csv", str(empty_ca), "--manifest", str(man), "--root", str(root)])

    firm2 = TradingFirm(load_config(root), clock=FixedClock(T0))
    with pytest.raises(CorporateActionDataError, match="unexplained jump"):
        firm2.run_backtest(in_sample_only=True)

    # Forged / invalid signature MUST still be rejected!
    firm2.data_store.save_jump_waiver(
        symbol="JUMPCO",
        trade_date=jump_day,
        reason="Unverified attempt",
        approved_by="attacker",
        signature="deadbeef",
        waived_at=T0,
    )
    with pytest.raises(CorporateActionDataError, match="unexplained jump"):
        firm2.run_backtest(in_sample_only=True)

    # Real Ed25519 owner-signed waiver passes and is audited!
    assert firm2._owner_handle.approval_signer is not None
    from trading_firm.domain.corporate_actions import JumpWaiver, jump_waiver_signing_bytes

    unsigned = JumpWaiver(
        symbol="JUMPCO",
        trade_date=jump_day,
        reason="Verified earnings announcement gap, no corporate action",
        approved_by="owner",
        signature="",
        waived_at=T0,
    )
    sig = firm2._owner_handle.approval_signer.sign_bytes(jump_waiver_signing_bytes(unsigned))
    firm2.data_store.save_jump_waiver(
        symbol=unsigned.symbol,
        trade_date=unsigned.trade_date,
        reason=unsigned.reason,
        approved_by=unsigned.approved_by,
        signature=sig,
        waived_at=unsigned.waived_at,
    )
    rep = firm2.run_backtest(in_sample_only=True)
    assert rep.data_is_official is True

