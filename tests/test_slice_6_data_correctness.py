"""Slice 6 tests: strict corporate actions (P1), verified PIT membership (P2), ISIN chaining,
ex-open/prev-close cross-check, fetch coverage, record-date-only lookup, broker CA processing,
CAS close-price break provenance, and Yahoo-never-primary guard."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from trading_firm.adapters.broker_paper_decimal import DecimalPaperBroker
from trading_firm.adapters.clock import FixedClock
from trading_firm.adapters.nifty_constituents import (
    load_verified_membership_csv,
    parse_current_nifty100_symbols,
    parse_delisted_csv,
)
from trading_firm.adapters.nse_bhavcopy import NseBhavcopyAdapter, parse_udiff_bhavcopy_csv
from trading_firm.adapters.nse_corporate_actions import (
    NseCorporateActionsAdapter,
    load_corporate_actions_csv,
    parse_nse_ca_json_rows,
    parse_nse_ca_subject,
    parse_symbolchange_csv,
)
from trading_firm.adapters.reconciliation import LedgerReconciliationAdapter
from trading_firm.agents.firm import TradingFirm
from trading_firm.config import load_config
from trading_firm.domain.corporate_actions import (
    DIVIDENDS_EXCLUDED_METHOD,
    ActionCoverageRecord,
    CorporateActionCoverageError,
    CorporateActionDataError,
    CorporateActionRecord,
    CorporateActionType,
    RawBar,
    SecurityIdentityLink,
    adjust_prices_strict,
    apply_action_to_position,
    assert_action_coverage,
    detect_unexplained_jumps,
)
from trading_firm.domain.market_data import (
    DataProvenance,
    SurvivorshipReport,
    UnofficialPrimarySourceError,
    compute_bars_hash,
    enforce_non_unofficial_primary,
)
from trading_firm.domain.membership import (
    MembershipCoverageError,
    SurvivorshipLimitExceededError,
    VerifiedConstituentInterval,
    assert_survivorship_within_limit,
    merge_identity_intervals,
    validate_membership_coverage,
)
from trading_firm.domain.types import OrderRequest, OrderSide
from trading_firm.strategy.backtester import run_backtest_suite
from trading_firm.strategy.momentum import compute_momentum_target_weights

PROJECT_ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)


def test_p1_regression_split_bonus_rights_and_ex_open_crosscheck() -> None:
    cfg = load_config(PROJECT_ROOT)
    clk = FixedClock(datetime(2026, 6, 12, 10, 15, tzinfo=UTC))

    # Build 420-session steadily rising stock (+0.15%/day) WITH a 10:1 split on day 260
    days: list[date] = []
    cur = date(2024, 1, 1)
    while len(days) < 420:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    split_day = days[260]

    raw_split: list[RawBar] = []
    raw_clean: list[RawBar] = []
    px_s = Decimal("1000")
    px_c = Decimal("100")
    for d in days:
        if d == split_day:
            px_s = px_s / Decimal("10")
        px_s = (px_s * Decimal("1.0015")).quantize(Decimal("0.01"))
        px_c = (px_c * Decimal("1.0015")).quantize(Decimal("0.01"))
        raw_split.append(RawBar(d, "SPLITCO", px_s, px_s, px_s, px_s, 100000 if d < split_day else 1000000, "INE001"))
        raw_clean.append(RawBar(d, "SPLITCO", px_c, px_c, px_c, px_c, 1000000, "INE001"))

    split_act = CorporateActionRecord(
        symbol="SPLITCO",
        isin="INE001",
        action_type=CorporateActionType.SPLIT,
        ex_date=split_day,
        ratio_num=Decimal("10"),
        ratio_den=Decimal("1"),
    )
    from trading_firm.domain.calendar import MarketCalendar

    cal = MarketCalendar("NSE_EQ", "Asia/Kolkata", "09:15", "15:30", date(2024, 1, 1), date(2027, 12, 31))
    adj_res = adjust_prices_strict(raw_split, [split_act], include_dividends=False, calendar=cal)
    assert adj_res.adjustment_method == DIVIDENDS_EXCLUDED_METHOD
    assert adj_res.excluded_symbols == {}

    def _run_bt(series_map: dict[str, Decimal]) -> float:
        df = pd.DataFrame([{"date": k, "symbol": "SPLITCO", "close": float(v)} for k, v in series_map.items()])
        close = df.pivot(index="date", columns="symbol", values="close").sort_index()
        mem = pd.DataFrame([{"symbol": "SPLITCO", "start_date": days[0].isoformat(), "end_date": days[-1].isoformat(), "sector": "Test"}])
        bench = pd.Series([100.0] * len(days), index=[x.isoformat() for x in days], name="BENCH")
        rep = run_backtest_suite(
            close, mem, bench, cfg.strategy, cfg.costs,
            cost_schedules=cfg.to_domain_cost_schedules(), holdout_start=days[340], clock=clk,
        )
        return rep.full_period.total_return_pct

    ret_adj = _run_bt({b.trade_date.isoformat(): b.close for b in adj_res.adjusted_bars})
    ret_clean = _run_bt({b.trade_date.isoformat(): b.close for b in raw_clean})
    assert abs(ret_adj - ret_clean) <= 0.05

    # Ex-open / prev-close mismatch MUST block/exclude the symbol (rule #1)
    bad_split = CorporateActionRecord(
        symbol="SPLITCO",
        isin="INE001",
        action_type=CorporateActionType.SPLIT,
        ex_date=split_day,
        ratio_num=Decimal("2"),  # wrong ratio vs actual 10:1 drop
        ratio_den=Decimal("1"),
    )
    bad_res = adjust_prices_strict(raw_split, [bad_split], factor_tolerance_pct=Decimal("15.0"), calendar=cal)
    assert "SPLITCO" in bad_res.excluded_symbols
    assert len(bad_res.factor_mismatches) == 1

    # Rights issue with explicit ratio + subscription price computes exact TERP
    r_bars = [
        RawBar(date(2026, 5, 1), "RTCO", Decimal("100"), Decimal("100"), Decimal("100"), Decimal("100"), 1000, "INE002"),
        RawBar(date(2026, 5, 4), "RTCO", Decimal("96"), Decimal("97"), Decimal("95"), Decimal("96"), 1200, "INE002"),
    ]
    # 1 new @ 80 per 4 held => TERP = (100*4 + 80*1)/5 = 96.00 exactly
    rights_ok = CorporateActionRecord(
        symbol="RTCO", isin="INE002", action_type=CorporateActionType.RIGHTS,
        ex_date=date(2026, 5, 4), ratio_num=Decimal("1"), ratio_den=Decimal("4"), subscription_price=Decimal("80"),
    )
    rt_res = adjust_prices_strict(r_bars, [rights_ok], calendar=cal)
    assert rt_res.adjusted_bars[0].close == Decimal("96.0000")
    assert rt_res.excluded_symbols == {}

    # Unknown rights / demerger factors are NEVER guessed (rule #4)
    rights_bad = CorporateActionRecord(
        symbol="RTCO", isin="INE002", action_type=CorporateActionType.RIGHTS,
        ex_date=date(2026, 5, 4), ratio_num=Decimal("1"), ratio_den=Decimal("4"), subscription_price=None,
    )
    demerger_bad = CorporateActionRecord(
        symbol="RTCO", isin="INE002", action_type=CorporateActionType.DEMERGER,
        ex_date=date(2026, 5, 4),
    )
    assert "RTCO" in adjust_prices_strict(r_bars, [rights_bad], calendar=cal).excluded_symbols
    assert "RTCO" in adjust_prices_strict(r_bars, [demerger_bad], calendar=cal).excluded_symbols


def test_isin_chaining_record_date_only_and_unexplained_jumps() -> None:
    links = [
        SecurityIdentityLink("OLDCO", "MIDCO", date(2025, 1, 1), old_isin="INEOLD1", new_isin="INEMID1"),
        SecurityIdentityLink("MIDCO", "NEWCO", date(2026, 1, 1), old_isin="INEMID1", new_isin="INENEW1"),
    ]
    raw = [
        RawBar(date(2024, 12, 31), "OLDCO", Decimal("100"), Decimal("100"), Decimal("100"), Decimal("100"), 100, "INEOLD1"),
        RawBar(date(2025, 6, 1), "MIDCO", Decimal("105"), Decimal("105"), Decimal("105"), Decimal("105"), 100, "INEMID1"),
        RawBar(date(2026, 6, 1), "NEWCO", Decimal("160"), Decimal("160"), Decimal("160"), Decimal("160"), 100, "INENEW1"),
    ]
    rec_only = CorporateActionRecord(
        symbol="NEWCO", isin="INENEW1", action_type=CorporateActionType.BONUS,
        ex_date=None, record_date=date(2026, 6, 1), ratio_num=Decimal("2"), ratio_den=Decimal("1"),
    )
    res = adjust_prices_strict(raw, [rec_only], identity_links=links)
    assert all(b.symbol == "NEWCO" and b.isin == "INENEW1" for b in res.adjusted_bars)
    assert "NEWCO" in res.record_date_only_symbols

    jumps, lookup = detect_unexplained_jumps(
        res.adjusted_bars, threshold_pct=Decimal("20.0"), record_date_only_symbols=res.record_date_only_symbols
    )
    assert len(jumps) == 1 and jumps[0].symbol == "NEWCO"
    assert "record_date_only" in jumps[0].reason
    assert lookup == ("NEWCO",)


def test_action_coverage_accepts_zero_rows_and_rejects_gaps() -> None:
    cov = [
        ActionCoverageRecord("RELIANCE", date(2026, 1, 1), date(2026, 6, 30), 0, "api", T0, "h1"),
    ]
    # Zero rows IS valid when covered (rule #2)
    assert_action_coverage(["RELIANCE"], date(2026, 1, 1), date(2026, 6, 30), cov)

    with pytest.raises(CorporateActionCoverageError, match="no coverage"):
        assert_action_coverage(["RELIANCE", "TCS"], date(2026, 1, 1), date(2026, 6, 30), cov)
    with pytest.raises(CorporateActionCoverageError, match="missing"):
        assert_action_coverage(["RELIANCE"], date(2026, 1, 1), date(2026, 12, 31), cov)


def test_p2_membership_coverage_pdf_hash_survivorship_and_momentum_guard() -> None:
    cfg = load_config(PROJECT_ROOT)
    # Empty membership MUST fail in both validate_membership_coverage and momentum.py
    with pytest.raises(MembershipCoverageError, match="empty"):
        validate_membership_coverage([], date(2026, 1, 1), date(2026, 6, 1))

    dates = [date(2025, 1, 1) + timedelta(days=i) for i in range(200)]
    close_df = pd.DataFrame(
        {"RELIANCE": [100.0 + i for i in range(200)]},
        index=[d.isoformat() for d in dates],
    )
    with pytest.raises(MembershipCoverageError, match="No active point-in-time"):
        compute_momentum_target_weights(
            close_df, pd.DataFrame(), dates[-1].isoformat(), 0.12, cfg.strategy
        )

    # Missing source_pdf_hash fails when require_pdf_hash=True (rule #8)
    no_pdf = [VerifiedConstituentInterval("RELIANCE", date(2023, 1, 1), date(2026, 12, 31), source_pdf_hash="")]
    with pytest.raises(MembershipCoverageError, match="source_pdf_hash"):
        validate_membership_coverage(no_pdf, date(2024, 1, 1), date(2025, 1, 1), require_pdf_hash=True)

    # Partial coverage / gap fails
    partial = [VerifiedConstituentInterval("OLDCO", date(2023, 1, 1), date(2024, 6, 30), source_pdf_hash="pdf1")]
    with pytest.raises(MembershipCoverageError, match="end_date"):
        validate_membership_coverage(partial, date(2023, 1, 1), date(2025, 1, 1), require_pdf_hash=True)

    # Identity merge coalesces renamed company timeline
    merged = merge_identity_intervals(
        [
            VerifiedConstituentInterval("OLDCO", date(2023, 1, 1), date(2024, 12, 31), source_pdf_hash="p1"),
            VerifiedConstituentInterval("NEWCO", date(2025, 1, 1), date(2026, 12, 31), source_pdf_hash="p2"),
        ],
        [SecurityIdentityLink("OLDCO", "NEWCO", date(2025, 1, 1))],
    )
    assert len(merged) == 1 and merged[0].symbol == "NEWCO"
    assert merged[0].start_date == date(2023, 1, 1) and merged[0].end_date == date(2026, 12, 31)

    # Survivorship limit: warns <= 2%, refuses > 2%
    warn_rep = SurvivorshipReport(100, 1, Decimal("1.00"), ("X",), "SURVIVORSHIP-BIAS WARNING: 1.00%")
    assert "WARNING" in assert_survivorship_within_limit(warn_rep, max_missing_pct=Decimal("2.0"))
    bad_rep = SurvivorshipReport(100, 5, Decimal("5.00"), ("X",), "SURVIVORSHIP-BIAS WARNING: 5.00%")
    with pytest.raises(SurvivorshipLimitExceededError, match="5.00%"):
        assert_survivorship_within_limit(bad_rep, max_missing_pct=Decimal("2.0"))


def test_broker_and_reconciliation_position_corporate_actions(tmp_path: Path) -> None:
    cfg = load_config(PROJECT_ROOT)
    clk = FixedClock(T0)
    broker = DecimalPaperBroker(
        db_path=tmp_path / "broker.db",
        initial_capital_inr=Decimal("1000000.00"),
        cost_schedules=cfg.to_domain_cost_schedules(),
        clock=clk,
    )
    broker.place_order(
        OrderRequest(
            order_id="o1",
            idempotency_key="k1",
            symbol="OLDCO",
            side=OrderSide.BUY,
            quantity=10,
            limit_price=Decimal("2000.00"),
            last_price=Decimal("2000.00"),
            data_timestamp=T0,
        )
    )
    rec = LedgerReconciliationAdapter(clk, expected_positions={"OLDCO": 10})
    split = CorporateActionRecord(
        symbol="OLDCO", action_type=CorporateActionType.SPLIT,
        ex_date=date(2026, 12, 31), ratio_num=Decimal("2"), ratio_den=Decimal("1"),
    )
    assert broker.apply_corporate_action(split) is True
    assert rec.apply_corporate_action(split) is True

    snap = broker.get_snapshot()
    assert snap.positions[0].symbol == "OLDCO"
    assert snap.positions[0].quantity == 20
    assert snap.positions[0].avg_price == Decimal("1001.00")  # halved from ~2002.00
    assert rec.reconcile_now({"OLDCO": 20}).matched is True

    rename = CorporateActionRecord(
        symbol="OLDCO", action_type=CorporateActionType.SYMBOL_CHANGE,
        ex_date=date(2026, 12, 31), new_symbol="NEWCO",
    )
    assert broker.apply_corporate_action(rename) is True
    assert rec.apply_corporate_action(rename) is True
    snap2 = broker.get_snapshot()
    assert snap2.positions[0].symbol == "NEWCO" and snap2.positions[0].quantity == 20
    assert rec.reconcile_now({"NEWCO": 20}).matched is True

    # Unknown demerger on position MUST raise (never guess!)
    dem = CorporateActionRecord(symbol="NEWCO", action_type=CorporateActionType.DEMERGER)
    with pytest.raises(CorporateActionDataError, match="unverified"):
        apply_action_to_position(symbol="NEWCO", quantity=20, avg_cost=Decimal("1000"), action=dem)


def test_adapters_parsers_cas_breaks_and_yahoo_never_primary(tmp_path: Path) -> None:
    # CAS close-price methodology breaks recorded in provenance (rule #6)
    import io
    import zipfile

    csv_txt = "TradDt,SctySrs,TckrSymb,OpnPric,HghPric,LwPric,ClsPric,TtlTradgVol\n2026-12-30,EQ,RELIANCE,1210,1225,1205,1220.70,1000\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("test.csv", csv_txt)
    ad = NseBhavcopyAdapter(
        cache_dir=tmp_path / "cache",
        clock=FixedClock(T0),
        min_interval_seconds=0.0,
        http_get_fn=lambda u, h, t: httpx.Response(200, content=buf.getvalue()),
    )
    _, prov = ad.fetch_eod_bars(start_date=date(2026, 12, 30), end_date=date(2026, 12, 30))
    assert any("2026-08-03" in n for n in prov.close_methodology_notes)
    assert any("2026-12-07" in n for n in prov.close_methodology_notes)

    # Yahoo never primary (rule #9)
    yahoo_prov = DataProvenance(
        "yahoo_finance_unofficial", "https://query1.finance.yahoo.com/", T0,
        "unadjusted", "UNOFFICIAL", "h", is_official=False, is_synthetic=False,
    )
    with pytest.raises(UnofficialPrimarySourceError, match="unofficial"):
        enforce_non_unofficial_primary(yahoo_prov, context="backtest")

    # Corporate actions JSON subject parser & adapter coverage proof
    rec_b, note_b = parse_nse_ca_subject(
        symbol="RELIANCE", isin="INE002A01018", subject="Bonus 1:1",
        ex_date=date(2024, 10, 28), record_date=date(2024, 10, 28),
        source="nse", retrieved_at=T0, content_hash="h",
    )
    assert rec_b is not None and rec_b.ratio_num == Decimal("2") and rec_b.ratio_den == Decimal("1") and note_b is None
    acts, rev = parse_nse_ca_json_rows(
        [{"symbol": "TCS", "series": "EQ", "isin": "INE467B", "subject": "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Re 1/- Per Share", "exDate": "01-Jun-2026", "recDate": "01-Jun-2026"}],
        source="nse", retrieved_at=T0, content_hash="h",
    )
    assert len(acts) == 1 and acts[0].ratio_num == Decimal("10") and rev == []

    ca_ad = NseCorporateActionsAdapter(
        clock=FixedClock(T0), min_interval_seconds=0.0,
        http_get_fn=lambda u, h, t: httpx.Response(200, json=[]),
    )
    fetched_a, covs, _ = ca_ad.fetch_for_symbols(symbols=["INFY"], start_date=date(2026, 1, 1), end_date=date(2026, 12, 31))
    assert fetched_a == [] and len(covs) == 1 and covs[0].row_count == 0

    # CSV loaders (symbolchange, delisted, nifty100 current, verified membership, actions CSV)
    links = parse_symbolchange_csv("NAME OF THE COMPANY,OLD SYMBOL,NEW SYMBOL,EFFECTIVE DATE\nFoo,OLD1,NEW1,10-MAY-2025\n")
    assert links[0].new_symbol == "NEW1"
    delisted = parse_delisted_csv("Symbol,Company,Delisted Date,Type of Delisting\nDEADCO,Dead Co,15-Apr-02,Voluntary\n")
    assert delisted["DEADCO"] == date(2002, 4, 15)
    assert "ABB" in parse_current_nifty100_symbols("Company Name,Industry,Symbol,Series,ISIN Code\nABB,Cap,ABB,EQ,INE117\n")

    mem_csv = tmp_path / "mem.csv"
    mem_csv.write_text("symbol,start_date,end_date,sector,isin,source_pdf_hash,reviewed_by\nRELIANCE,2026-01-01,2026-12-31,Energy,INE002,sha256abc,owner\n", encoding="utf-8")
    ivs, mhash = load_verified_membership_csv(mem_csv, require_pdf_hash=True)
    assert len(ivs) == 1 and len(mhash) == 64

    ca_csv = tmp_path / "ca.csv"
    ca_csv.write_text("symbol,isin,action_type,ex_date,record_date,ratio_num,ratio_den,subscription_price,cash_amount,new_symbol,new_isin,note\nRELIANCE,INE002,BONUS,2024-10-28,2024-10-28,2,1,,0,,,1:1 bonus\n", encoding="utf-8")
    c_acts, c_hash = load_corporate_actions_csv(ca_csv, clock=FixedClock(T0))
    assert len(c_acts) == 1 and len(c_hash) == 64

    # Production TradingFirm refuses unofficial primary & missing membership/CA coverage
    cfg = load_config(PROJECT_ROOT)
    cfg.firm.db_path = str(tmp_path / "gate.db")
    cfg.firm.kill_switch_file = str(tmp_path / "ks.state")
    cfg.firm.audit_anchor_file = str(tmp_path / "anc.jsonl")
    cfg.firm.allow_dev_self_sign = True
    f = TradingFirm(cfg, clock=FixedClock(T0))
    bars = parse_udiff_bhavcopy_csv(csv_txt)
    f.data_store.load_ohlcv_bars(bars, DataProvenance("yahoo_finance_unofficial", "http://y", T0, "unadj", "UNOFFICIAL", compute_bars_hash(bars), False, False))
    with pytest.raises(UnofficialPrimarySourceError):
        f.run_backtest()
    assert f.run_cycle().status == "BLOCKED_DATA_CORRECTNESS"


@given(
    ratio_num=st.integers(min_value=2, max_value=10),
    base_price=st.integers(min_value=100, max_value=5000),
)
@settings(max_examples=25, deadline=None)
def test_property_split_adjustment_preserves_pre_ex_returns_and_is_invertible(
    ratio_num: int, base_price: int
) -> None:
    p1 = Decimal(base_price)
    p2 = (p1 * Decimal("1.05")).quantize(Decimal("0.01"))
    p3 = (p2 / Decimal(ratio_num)).quantize(Decimal("0.01"))
    raw = [
        RawBar(date(2026, 1, 1), "PCO", p1, p1, p1, p1, 1000, "INEP"),
        RawBar(date(2026, 1, 2), "PCO", p2, p2, p2, p2, 1000, "INEP"),
        RawBar(date(2026, 1, 5), "PCO", p3, p3, p3, p3, 1000 * ratio_num, "INEP"),
    ]
    act = CorporateActionRecord(
        symbol="PCO", isin="INEP", action_type=CorporateActionType.SPLIT,
        ex_date=date(2026, 1, 5), ratio_num=Decimal(ratio_num), ratio_den=Decimal("1"),
    )
    from trading_firm.domain.calendar import MarketCalendar

    cal = MarketCalendar("NSE_EQ", "Asia/Kolkata", "09:15", "15:30", date(2025, 1, 1), date(2027, 12, 31))
    res = adjust_prices_strict(raw, [act], factor_tolerance_pct=Decimal("20.0"), calendar=cal)
    assert res.excluded_symbols == {}
    a1, a2, a3 = res.adjusted_bars
    # Pre-ex percentage return equals raw percentage return
    raw_ret = (p2 - p1) / p1
    adj_ret = (a2.close - a1.close) / a1.close
    assert abs(raw_ret - adj_ret) < Decimal("0.001")
    # Factor is invertible back to raw close
    inv = (a1.close / a1.adjustment_factor).quantize(Decimal("0.01"))
    assert abs(inv - p1) <= Decimal("0.05")
    assert a3.adjustment_factor == Decimal("1.000000")


def test_corporate_actions_and_membership_100_branch_edges_and_e2e(tmp_path: Path) -> None:
    from trading_firm.domain.corporate_actions import (
        TOTAL_RETURN_METHOD,
        build_identity_resolver,
        resolve_canonical_isin,
        resolve_canonical_symbol,
    )

    # Cycle-safe symbol/ISIN resolution + empty ISIN + same-symbol ISIN change
    sm, im = build_identity_resolver(
        [SecurityIdentityLink("SAME", "SAME", date(2025, 1, 1), old_isin="INE1", new_isin="INE2")]
    )
    assert sm == {} and im == {"INE1": "INE2"}
    assert resolve_canonical_symbol("A", {"A": "B", "B": "A"}) == "B"
    assert resolve_canonical_isin("", {"INE1": "INE2"}) == ""
    assert resolve_canonical_isin("INE1", {"INE1": "INE2", "INE2": "INE1"}) == "INE2"

    # Public-interface rounding check: 3:1 split produces 6dp adjustment_factor (0.333333)
    from trading_firm.domain.calendar import MarketCalendar

    cal26 = MarketCalendar("NSE_EQ", "Asia/Kolkata", "09:15", "15:30", date(2025, 1, 1), date(2027, 12, 31))
    tri_bars = [
        RawBar(date(2026, 1, 2), "TRI", Decimal("300"), Decimal("300"), Decimal("300"), Decimal("300"), 100, "INETRI"),
        RawBar(date(2026, 1, 5), "TRI", Decimal("100"), Decimal("100"), Decimal("100"), Decimal("100"), 300, "INETRI"),
    ]
    tri_res = adjust_prices_strict(
        tri_bars,
        [CorporateActionRecord("TRI", CorporateActionType.SPLIT, ex_date=date(2026, 1, 5), isin="INETRI", ratio_num=Decimal("3"), ratio_den=Decimal("1"))],
        calendar=cal26,
    )
    assert tri_res.adjusted_bars[0].adjustment_factor == Decimal("0.333333")

    # Coverage edge cases: non-overlapping range, start gap, internal gap, extending end
    cov = [
        ActionCoverageRecord("S1", date(2025, 1, 1), date(2025, 2, 1), 0, "src", T0, "h"),
        ActionCoverageRecord("S1", date(2026, 1, 10), date(2026, 1, 20), 0, "src", T0, "h"),
        ActionCoverageRecord("S2", date(2026, 1, 1), date(2026, 1, 5), 0, "src", T0, "h"),
        ActionCoverageRecord("S2", date(2026, 1, 10), date(2026, 1, 20), 0, "src", T0, "h"),
        ActionCoverageRecord("S3", date(2026, 1, 1), date(2026, 1, 10), 0, "src", T0, "h"),
        ActionCoverageRecord("S3", date(2026, 1, 5), date(2026, 1, 8), 0, "src", T0, "h"),
        ActionCoverageRecord("S3", date(2026, 1, 11), date(2026, 1, 20), 0, "src", T0, "h"),
        ActionCoverageRecord("S4", date(2025, 1, 1), date(2025, 1, 5), 0, "src", T0, "h"),
        ActionCoverageRecord("S5", date(2026, 1, 1), date(2026, 1, 10), 0, "src", T0, "h"),
    ]
    assert_action_coverage(["S3"], date(2026, 1, 1), date(2026, 1, 20), cov)
    for bad_sym in ("S1", "S2", "S4", "S5"):
        with pytest.raises(CorporateActionCoverageError):
            assert_action_coverage([bad_sym], date(2026, 1, 1), date(2026, 1, 20), cov)

    # _compute_price_multiplier edge branches via adjust_prices_strict
    bars = [
        RawBar(date(2026, 1, 1), "E1", Decimal("100"), Decimal("100"), Decimal("100"), Decimal("100"), 100, "INE1"),
        RawBar(date(2026, 1, 2), "E1", Decimal("100"), Decimal("100"), Decimal("100"), Decimal("100"), 100, "INE1"),
        RawBar(date(2026, 1, 3), "E1", Decimal("100"), Decimal("100"), Decimal("100"), Decimal("100"), 100, "INE1"),
    ]
    # Split missing ratio
    assert "E1" in adjust_prices_strict(
        bars, [CorporateActionRecord("E1", CorporateActionType.SPLIT, ex_date=date(2026, 1, 2), isin="INE1")]
    ).excluded_symbols
    # Rights missing prior close (ex_date on first bar)
    assert "E1" in adjust_prices_strict(
        bars,
        [CorporateActionRecord(
            "E1", CorporateActionType.RIGHTS, ex_date=date(2026, 1, 1), isin="INE1",
            ratio_num=Decimal("1"), ratio_den=Decimal("4"), subscription_price=Decimal("80"),
        )],
    ).excluded_symbols
    # Merger with valid explicit factor
    m_res = adjust_prices_strict(
        bars,
        [CorporateActionRecord(
            "E1", CorporateActionType.MERGER, ex_date=date(2026, 1, 2), isin="INE1",
            ratio_num=Decimal("2"), ratio_den=Decimal("1"),
        )],
    )
    assert m_res.excluded_symbols == {} and m_res.adjusted_bars[0].close == Decimal("50.0000")
    # Merger missing ratio excluded
    assert "E1" in adjust_prices_strict(
        bars, [CorporateActionRecord("E1", CorporateActionType.MERGER, ex_date=date(2026, 1, 2), isin="INE1")]
    ).excluded_symbols
    # Dividend included (total-return) vs zero dividend fallback
    d_res = adjust_prices_strict(
        bars,
        [
            CorporateActionRecord("E1", CorporateActionType.DIVIDEND, ex_date=date(2026, 1, 2), isin="INE1", cash_amount=Decimal("5")),
            CorporateActionRecord("E1", CorporateActionType.DIVIDEND, ex_date=date(2026, 1, 3), isin="INE1", cash_amount=Decimal("0")),
            CorporateActionRecord("E1", CorporateActionType.SYMBOL_CHANGE, ex_date=date(2026, 1, 2), isin="INE1", new_symbol="E1NEW"),
        ],
        include_dividends=True,
    )
    assert d_res.adjustment_method == TOTAL_RETURN_METHOD
    assert d_res.adjusted_bars[0].close == Decimal("95.0000")
    # Dividend excluded skips adjustment completely
    d_excl = adjust_prices_strict(
        bars,
        [CorporateActionRecord("E1", CorporateActionType.DIVIDEND, ex_date=date(2026, 1, 2), isin="INE1", cash_amount=Decimal("5"))],
        include_dividends=False,
    )
    assert d_excl.adjusted_bars[0].close == Decimal("100.0000")
    # Unknown action type / symbol change without ex_date skips cleanly
    assert adjust_prices_strict(
        bars,
        [
            CorporateActionRecord("E1", CorporateActionType.SYMBOL_CHANGE, ex_date=None, isin="INE1", new_symbol="E1"),
            CorporateActionRecord("E1", CorporateActionType.SYMBOL_CHANGE, ex_date=date(2026, 1, 2), isin="INE1", new_symbol="E1", new_isin="INE1B"),
        ],
    ).excluded_symbols == {}

    # Jump detector skips non-positive prev_close and flags normal jump
    from trading_firm.domain.corporate_actions import AdjustedBar

    j_flags, j_syms = detect_unexplained_jumps(
        [
            AdjustedBar(date(2026, 1, 1), "Z", "Z", Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0"), 1, Decimal("1")),
            AdjustedBar(date(2026, 1, 2), "Z", "Z", Decimal("100"), Decimal("100"), Decimal("100"), Decimal("100"), 1, Decimal("1")),
            AdjustedBar(date(2026, 1, 3), "Z", "Z", Decimal("140"), Decimal("140"), Decimal("140"), Decimal("140"), 1, Decimal("1")),
        ]
    )
    assert len(j_flags) == 1 and j_flags[0].reason == "unexplained_jump_exceeds_threshold" and j_syms == ("Z",)

    # apply_action_to_position edge branches
    assert apply_action_to_position(
        symbol="A", quantity=0, avg_cost=Decimal("100"),
        action=CorporateActionRecord("A", CorporateActionType.SPLIT, ratio_num=Decimal("2"), ratio_den=Decimal("1")),
    ).applied is False
    with pytest.raises(CorporateActionDataError, match="new_symbol"):
        apply_action_to_position(
            symbol="A", quantity=10, avg_cost=Decimal("100"),
            action=CorporateActionRecord("A", CorporateActionType.SYMBOL_CHANGE),
        )
    with pytest.raises(CorporateActionDataError, match="positive ratio"):
        apply_action_to_position(
            symbol="A", quantity=10, avg_cost=Decimal("100"),
            action=CorporateActionRecord("A", CorporateActionType.SPLIT),
        )

    # Membership edge branches: disjoint intervals, inverted range, inverted interval, internal gap, overlapping span
    disjoint = merge_identity_intervals(
        [
            VerifiedConstituentInterval("A", date(2024, 1, 1), date(2024, 3, 1), source_pdf_hash="p1"),
            VerifiedConstituentInterval("A", date(2024, 6, 1), date(2024, 8, 1), source_pdf_hash="p2"),
        ],
        [],
    )
    assert len(disjoint) == 2
    with pytest.raises(MembershipCoverageError, match="Invalid coverage range"):
        validate_membership_coverage(disjoint, date(2024, 5, 1), date(2024, 1, 1))
    with pytest.raises(MembershipCoverageError, match="inverted"):
        validate_membership_coverage(
            [VerifiedConstituentInterval("A", date(2024, 6, 1), date(2024, 1, 1))],
            date(2024, 1, 1), date(2024, 6, 1),
        )
    with pytest.raises(MembershipCoverageError, match="start_date"):
        validate_membership_coverage(disjoint, date(2023, 12, 1), date(2024, 2, 1))
    with pytest.raises(MembershipCoverageError, match="gap"):
        validate_membership_coverage(disjoint, date(2024, 1, 1), date(2024, 8, 1))
    # Overlapping extending span succeeds cleanly
    ov = [
        VerifiedConstituentInterval("A", date(2024, 1, 1), date(2024, 6, 1), source_pdf_hash="p1"),
        VerifiedConstituentInterval("B", date(2024, 3, 1), date(2024, 5, 1), source_pdf_hash="p2"),
        VerifiedConstituentInterval("C", date(2024, 4, 1), date(2024, 12, 31), source_pdf_hash="p3"),
    ]
    assert validate_membership_coverage(ov, date(2024, 1, 1), date(2024, 12, 31), require_pdf_hash=True) == (
        date(2024, 1, 1), date(2024, 12, 31)
    )

    # Full E2E production TradingFirm pass when official bhavcopy + PDF-hashed membership + CA coverage + adjusted prices loaded
    cfg = load_config(PROJECT_ROOT)
    cfg.firm.db_path = str(tmp_path / "e2e_ok.db")
    cfg.firm.kill_switch_file = str(tmp_path / "e2e.state")
    cfg.firm.audit_anchor_file = str(tmp_path / "e2e_anc.jsonl")
    cfg.firm.allow_dev_self_sign = True
    f = TradingFirm(cfg, clock=FixedClock(datetime(2026, 12, 31, 10, 0, tzinfo=UTC)))

    e_days: list[date] = []
    dc = date(2025, 1, 1)
    while len(e_days) < 220:
        if dc.weekday() < 5:
            e_days.append(dc)
        dc += timedelta(days=1)
    from trading_firm.domain.market_data import OhlcvBar

    e_raw = [
        RawBar(d, "RELIANCE", Decimal(1000 + i), Decimal(1002 + i), Decimal(999 + i), Decimal(1000 + i), 10000, "INE002")
        for i, d in enumerate(e_days)
    ]
    ohlcv = [
        OhlcvBar(b.trade_date, b.symbol, b.open, b.high, b.low, b.close, b.volume, b.isin)
        for b in e_raw
    ]
    bench = pd.Series([100.0 + i * 0.1 for i in range(len(e_days))], index=[d.isoformat() for d in e_days])
    prov = DataProvenance(
        "nse_udiff_bhavcopy", "https://nsearchives.nseindia.com/content/cm/", T0,
        "raw_unadjusted_eod", "official", compute_bars_hash(ohlcv), True, False,
        close_methodology_notes=("2026-08-03 CAS phase-1 break",),
    )
    f.data_store.load_ohlcv_bars(ohlcv, prov, benchmark=bench)
    f.data_store.save_verified_membership(
        [VerifiedConstituentInterval("RELIANCE", e_days[0], e_days[-1], "Energy", "INE002", "pdf_hash_1", "owner")],
        file_hash="mem_hash_1", source_name="reviewed_csv", updated_at=T0,
    )
    adj_res = adjust_prices_strict(e_raw, [], include_dividends=False)
    f.data_store.save_corporate_actions(
        [],
        [ActionCoverageRecord("RELIANCE", e_days[0], e_days[-1], 0, "nse_api", T0, "ca_hash_1")],
        file_hash="ca_hash_1", source_name="nse_api", adjustment_method=adj_res.adjustment_method, updated_at=T0,
    )
    from trading_firm.domain.corporate_actions import (
        compute_actions_inputs_hash,
        compute_raw_inputs_hash,
    )

    f.data_store.save_adjusted_bars(
        adj_res.adjusted_bars,
        raw_input_hash=compute_raw_inputs_hash(e_raw),
        actions_input_hash=compute_actions_inputs_hash([]),
        adjustment_method=adj_res.adjustment_method,
        updated_at=T0,
    )
    f.config.strategy.holdout_start = e_days[180]
    rep = f.run_backtest(in_sample_only=True)
    assert rep.corporate_actions_hash == "ca_hash_1"
    assert rep.membership_hash == "mem_hash_1"
    assert rep.survivorship_missing_pct == "0.00"
    assert rep.data_adjustment_method == DIVIDENDS_EXCLUDED_METHOD
    assert rep.close_methodology_notes == ["2026-08-03 CAS phase-1 break"]


def test_f6_recorded_fixtures_corporate_actions_and_constituents(tmp_path: Path) -> None:
    """F6: Recorded-format fixture tests raising both data adapters to >= 95% coverage."""
    from trading_firm.adapters.nse_corporate_actions import (
        build_coverage_from_manifest,
        load_coverage_manifest,
    )

    # 1. Real-format NSE JSON rows: ambiguous subjects, record-date-only, missing ISIN, non-EQ, errors
    raw_rows = [
        {"symbol": "", "series": "EQ", "subject": "Bonus 1:1"},
        {"symbol": "BONDCO", "series": "N1", "subject": "Interest Payment"},
        {"symbol": "SPLITBAD", "series": "EQ", "isin": "", "subject": "Face Value Split details awaited", "exDate": "-", "recDate": "15-May-2026"},
        {"symbol": "SPLITZERO", "series": "EQ", "isin": "INE1", "subject": "Split From Rs 10/- To Rs 0/-", "exDate": "15-May-2026"},
        {"symbol": "BONUSBAD", "series": "EQ", "isin": "INE2", "subject": "Bonus issue announced", "exDate": "bad-date"},
        {"symbol": "BONUSZERO", "series": "EQ", "isin": "INE3", "subject": "Bonus 0:1", "exDate": "15-May-2026"},
        {"symbol": "RIGHTSOK", "series": "EQ", "isin": "INE4", "subject": "Rights 1:4 @ Rs. 80", "exDate": "15-May-2026", "recDate": "15-May-2026"},
        {"symbol": "RIGHTSBAD", "series": "EQ", "isin": "INE5", "subject": "Rights issue TBD", "exDate": "16-May-2026"},
        {"symbol": "DEMERGE", "series": "EQ", "isin": "INE6", "subject": "Demerger / Scheme of Arrangement", "exDate": "17-May-2026"},
        {"symbol": "DIVCO", "series": "EQ", "isin": "INE7", "subject": "Interim Dividend - Rs 12.50 Per Share", "exDate": "18-May-2026"},
        {"symbol": "AGMCO", "series": "EQ", "isin": "INE8", "subject": "Annual General Meeting", "exDate": "19-May-2026"},
    ]
    acts, rev = parse_nse_ca_json_rows(raw_rows, source="fixture", retrieved_at=T0, content_hash="hfix")
    types = {a.symbol: a.action_type for a in acts}
    assert types["RIGHTSOK"] == CorporateActionType.RIGHTS
    assert types["RIGHTSBAD"] == CorporateActionType.RIGHTS
    assert types["DEMERGE"] == CorporateActionType.DEMERGER
    assert types["DIVCO"] == CorporateActionType.DIVIDEND
    assert "AGMCO" not in types and "BONDCO" not in types
    assert any("unparseable split" in r for r in rev)
    assert any("non-positive split" in r for r in rev)
    assert any("unparseable bonus" in r for r in rev)
    assert any("non-positive bonus" in r for r in rev)
    assert any("rights missing ratio/price" in r for r in rev)
    assert any("demerger/scheme" in r for r in rev)
    assert acts[0].ex_date == date(2026, 5, 15) and acts[0].subscription_price == Decimal("80")
    assert next(a for a in acts if a.symbol == "RIGHTSBAD").ratio_num is None

    # Record-date-only split directly via parse_nse_ca_subject
    rd_rec, rd_note = parse_nse_ca_subject(
        symbol="RDCO", isin="", subject="Face Value Split From Rs 10/- To Rs 2/-",
        ex_date=None, record_date=date(2026, 6, 1),
        source="fixture", retrieved_at=T0, content_hash="hfix",
    )
    assert rd_rec is not None and rd_rec.ex_date is None and rd_rec.record_date == date(2026, 6, 1) and rd_note is None

    # Symbol change ignores identical old/new or bad date rows
    sc_links = parse_symbolchange_csv(
        "NAME OF THE COMPANY,OLD SYMBOL,NEW SYMBOL,EFFECTIVE DATE\n"
        "Same,AAA,AAA,10-MAY-2025\n"
        "BadDate,BBB,CCC,invalid\n"
        "Ok,OLD1,NEW1,10-MAY-2025\n"
    )
    assert len(sc_links) == 1 and sc_links[0].old_symbol == "OLD1"

    # Actions CSV skips blank symbol rows
    ca_csv = tmp_path / "ca_blank.csv"
    ca_csv.write_text(
        "symbol,isin,action_type,ex_date,record_date,ratio_num,ratio_den,subscription_price,cash_amount,new_symbol,new_isin,note\n"
        ",,,,,,,,,,,\n"
        "TCS,INE467B,DIVIDEND,2026-06-01,2026-06-01,,,,10,,,div\n",
        encoding="utf-8",
    )
    c_acts, c_hash = load_corporate_actions_csv(ca_csv, clock=FixedClock(T0))
    assert len(c_acts) == 1 and c_acts[0].symbol == "TCS"

    # 2. Coverage manifest validation errors & happy path
    bad_man = tmp_path / "bad.json"
    bad_man.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        load_coverage_manifest(bad_man)
    for patch, msg in [
        ({"retrieved_at": "2026-12-31T10:00:00+00:00", "source_hash": "h", "symbols": ["A"], "start_date": "2026-01-01", "end_date": "2026-01-02"}, "source"),
        ({"source": "s", "source_hash": "h", "symbols": ["A"], "start_date": "2026-01-01", "end_date": "2026-01-02"}, "retrieved_at"),
        ({"source": "s", "retrieved_at": "2026-12-31T10:00:00+00:00", "symbols": ["A"], "start_date": "2026-01-01", "end_date": "2026-01-02"}, "source_hash"),
        ({"source": "s", "retrieved_at": "2026-12-31T10:00:00+00:00", "source_hash": "h", "symbols": [], "start_date": "2026-01-01", "end_date": "2026-01-02"}, "non-empty"),
        ({"source": "s", "retrieved_at": "2026-12-31T10:00:00+00:00", "source_hash": "h", "symbols": ["  "], "start_date": "2026-01-01", "end_date": "2026-01-02"}, "valid symbol"),
        ({"source": "s", "retrieved_at": "2026-12-31T10:00:00+00:00", "source_hash": "h", "symbols": ["A"], "start_date": "2026-02-01", "end_date": "2026-01-02"}, "start_date > end_date"),
    ]:
        import json as _json

        bad_man.write_text(_json.dumps(patch), encoding="utf-8")
        with pytest.raises(ValueError, match=msg):
            load_coverage_manifest(bad_man)

    import json as _json

    good_man = tmp_path / "good.json"
    good_man.write_text(
        _json.dumps(
            {
                "source": "nse_api",
                "retrieved_at": "2026-12-31T10:00:00+00:00",
                "source_hash": "sh1",
                "symbols": ["TCS", "INFY"],
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
            }
        ),
        encoding="utf-8",
    )
    man = load_coverage_manifest(good_man)
    covs = build_coverage_from_manifest(man, c_acts, csv_hash=c_hash)
    assert len(covs) == 2 and {c.symbol: c.row_count for c in covs} == {"INFY": 0, "TCS": 1}

    # 3. Adapter throttling (sleeps when < min_interval; skips sleep once elapsed >= min_interval) + HTTP 500 error branch
    slept: list[float] = []
    clk_ad = FixedClock(T0)
    ad_ok = NseCorporateActionsAdapter(
        clock=clk_ad,
        min_interval_seconds=2.0,
        sleep_fn=slept.append,
        http_get_fn=lambda u, h, t: httpx.Response(200, json=[]),
    )
    ad_ok.fetch_for_symbols(symbols=["A", "B"], start_date=date(2026, 1, 1), end_date=date(2026, 1, 31))
    assert slept == [2.0]
    clk_ad.advance(seconds=5)
    ad_ok.fetch_for_symbols(symbols=["C"], start_date=date(2026, 1, 1), end_date=date(2026, 1, 31))
    assert slept == [2.0]

    ad_err = NseCorporateActionsAdapter(
        clock=FixedClock(T0),
        min_interval_seconds=0.0,
        http_get_fn=lambda u, h, t: httpx.Response(503, text="unavailable"),
    )
    with pytest.raises(RuntimeError, match="HTTP 503"):
        ad_err.fetch_for_symbols(symbols=["TCS"], start_date=date(2026, 1, 1), end_date=date(2026, 1, 31))

    # 4. nifty_constituents edge branches: blank row, missing PDF hash, empty CSV, bad delisted dates
    mem_blank = tmp_path / "mem_blank.csv"
    mem_blank.write_text(
        "symbol,start_date,end_date,sector,isin,source_pdf_hash,reviewed_by\n"
        ",,,,,, \n"
        "TCS,2026-01-01,2026-12-31,IT,INE467B,pdf123,owner\n",
        encoding="utf-8",
    )
    ivs, _ = load_verified_membership_csv(mem_blank, require_pdf_hash=True)
    assert len(ivs) == 1

    mem_nopdf = tmp_path / "mem_nopdf.csv"
    mem_nopdf.write_text(
        "symbol,start_date,end_date,sector,isin,source_pdf_hash,reviewed_by\n"
        "TCS,2026-01-01,2026-12-31,IT,INE467B,,owner\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="source_pdf_hash"):
        load_verified_membership_csv(mem_nopdf, require_pdf_hash=True)

    mem_empty = tmp_path / "mem_empty.csv"
    mem_empty.write_text("symbol,start_date,end_date,sector,isin,source_pdf_hash,reviewed_by\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no constituent intervals"):
        load_verified_membership_csv(mem_empty, require_pdf_hash=False)

    dl = parse_delisted_csv(
        "Symbol,Company,Delisted Date,Type of Delisting\n"
        ",NoSym,15-Apr-02,Voluntary\n"
        "BADDT,Bad Date,not-a-date,Voluntary\n"
        "GOODCO,Good,2024-03-15,Merger\n"
    )
    assert dl == {"GOODCO": date(2024, 3, 15)}


