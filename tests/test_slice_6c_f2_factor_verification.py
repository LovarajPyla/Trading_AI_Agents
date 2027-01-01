"""Slice 6c TDD regression tests for F2 (strict corporate-action factor verification)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from trading_firm.domain.calendar import MarketCalendar
from trading_firm.domain.corporate_actions import (
    CorporateActionRecord,
    CorporateActionType,
    FactorVerificationStatus,
    RawBar,
    adjust_prices_strict,
    detect_unexplained_jumps,
)


def _cal(start: date = date(2026, 1, 1), end: date = date(2026, 12, 31), holidays: frozenset[date] = frozenset()) -> MarketCalendar:
    return MarketCalendar(
        market_id="NSE_EQ",
        timezone_name="Asia/Kolkata",
        regular_open="09:15",
        regular_close="15:30",
        coverage_start=start,
        coverage_end=end,
        holidays=holidays,
    )


def test_f2_missing_calendar_produces_explicit_unverified_review_result() -> None:
    bars = [
        RawBar(date(2026, 5, 4), "SPLITX", Decimal("1000"), Decimal("1000"), Decimal("1000"), Decimal("1000"), 1000, "INESX"),
        RawBar(date(2026, 5, 5), "SPLITX", Decimal("100"), Decimal("100"), Decimal("100"), Decimal("100"), 10000, "INESX"),
    ]
    split = CorporateActionRecord(
        "SPLITX", CorporateActionType.SPLIT, ex_date=date(2026, 5, 5),
        isin="INESX", ratio_num=Decimal("10"), ratio_den=Decimal("1"),
    )
    res = adjust_prices_strict(bars, [split], calendar=None)
    assert "SPLITX" in res.excluded_symbols
    assert any("calendar" in r.lower() for r in res.review_required)
    assert res.factor_verifications[0].status == FactorVerificationStatus.MISSING_CALENDAR_EVIDENCE


def test_f2_calendar_missing_coverage_for_ex_date_is_unverified() -> None:
    bars = [
        RawBar(date(2026, 5, 4), "SPLITX", Decimal("1000"), Decimal("1000"), Decimal("1000"), Decimal("1000"), 1000, "INESX"),
        RawBar(date(2026, 5, 5), "SPLITX", Decimal("100"), Decimal("100"), Decimal("100"), Decimal("100"), 10000, "INESX"),
    ]
    split = CorporateActionRecord(
        "SPLITX", CorporateActionType.SPLIT, ex_date=date(2026, 5, 5),
        isin="INESX", ratio_num=Decimal("10"), ratio_den=Decimal("1"),
    )
    short_cal = _cal(start=date(2026, 1, 1), end=date(2026, 4, 30))
    res = adjust_prices_strict(bars, [split], calendar=short_cal)
    assert "SPLITX" in res.excluded_symbols
    assert res.factor_verifications[0].status == FactorVerificationStatus.MISSING_CALENDAR_EVIDENCE

    # ex_date == coverage_start => previous trading day falls before coverage_start
    edge_cal = _cal(start=date(2026, 5, 5), end=date(2026, 12, 31))
    res_edge = adjust_prices_strict(bars, [split], calendar=edge_cal)
    assert "SPLITX" in res_edge.excluded_symbols
    assert res_edge.factor_verifications[0].status == FactorVerificationStatus.MISSING_CALENDAR_EVIDENCE


def test_f2_missing_ex_date_bar_and_missing_prev_bar_and_non_adjacent_prev_session() -> None:
    cal = _cal(holidays=frozenset({date(2026, 5, 1)}))
    # 1. Missing ex-date bar (05-04 and 05-06 present, ex_date 05-05 absent)
    bars_no_ex = [
        RawBar(date(2026, 5, 4), "NOEX", Decimal("1000"), Decimal("1000"), Decimal("1000"), Decimal("1000"), 1000, "INENOX"),
        RawBar(date(2026, 5, 6), "NOEX", Decimal("100"), Decimal("100"), Decimal("100"), Decimal("100"), 10000, "INENOX"),
    ]
    act_no_ex = CorporateActionRecord(
        "NOEX", CorporateActionType.SPLIT, ex_date=date(2026, 5, 5),
        isin="INENOX", ratio_num=Decimal("2"), ratio_den=Decimal("1"),
    )
    res_no_ex = adjust_prices_strict(bars_no_ex, [act_no_ex], calendar=cal)
    assert "NOEX" in res_no_ex.excluded_symbols
    assert res_no_ex.factor_verifications[0].status == FactorVerificationStatus.MISSING_EX_DATE_BAR
    assert any("ex-date bar missing" in r.lower() for r in res_no_ex.review_required)

    # 2. Missing previous-session bar (ex_date == first bar)
    bars_no_prev = [
        RawBar(date(2026, 5, 5), "NOPREV", Decimal("100"), Decimal("100"), Decimal("100"), Decimal("100"), 10000, "INENP"),
        RawBar(date(2026, 5, 6), "NOPREV", Decimal("101"), Decimal("101"), Decimal("101"), Decimal("101"), 10000, "INENP"),
    ]
    act_no_prev = CorporateActionRecord(
        "NOPREV", CorporateActionType.BONUS, ex_date=date(2026, 5, 5),
        isin="INENP", ratio_num=Decimal("2"), ratio_den=Decimal("1"),
    )
    res_no_prev = adjust_prices_strict(bars_no_prev, [act_no_prev], calendar=cal)
    assert "NOPREV" in res_no_prev.excluded_symbols
    assert res_no_prev.factor_verifications[0].status == FactorVerificationStatus.MISSING_PREV_SESSION_BAR

    # 3. Non-adjacent previous session (15-day gap: 2026-04-20 -> 2026-05-05)
    bars_gap = [
        RawBar(date(2026, 4, 20), "GAPCO", Decimal("1000"), Decimal("1000"), Decimal("1000"), Decimal("1000"), 1000, "INEGAP"),
        RawBar(date(2026, 5, 5), "GAPCO", Decimal("500"), Decimal("500"), Decimal("500"), Decimal("500"), 2000, "INEGAP"),
    ]
    act_gap = CorporateActionRecord(
        "GAPCO", CorporateActionType.SPLIT, ex_date=date(2026, 5, 5),
        isin="INEGAP", ratio_num=Decimal("2"), ratio_den=Decimal("1"),
    )
    res_gap = adjust_prices_strict(bars_gap, [act_gap], calendar=cal)
    assert "GAPCO" in res_gap.excluded_symbols
    assert res_gap.factor_verifications[0].status == FactorVerificationStatus.NON_ADJACENT_PREV_SESSION

    # 4. Holiday + weekend adjacent previous session (2026-04-30 Thu -> holiday Fri 05-01 -> Sat/Sun -> Mon 05-04) VERIFIES!
    bars_hol = [
        RawBar(date(2026, 4, 30), "HOLCO", Decimal("1000"), Decimal("1000"), Decimal("1000"), Decimal("1000"), 1000, "INEHOL"),
        RawBar(date(2026, 5, 4), "HOLCO", Decimal("500"), Decimal("505"), Decimal("495"), Decimal("500"), 2000, "INEHOL"),
    ]
    act_hol = CorporateActionRecord(
        "HOLCO", CorporateActionType.SPLIT, ex_date=date(2026, 5, 4),
        isin="INEHOL", ratio_num=Decimal("2"), ratio_den=Decimal("1"),
    )
    res_hol = adjust_prices_strict(bars_hol, [act_hol], calendar=cal)
    assert res_hol.excluded_symbols == {}
    assert res_hol.factor_verifications[0].status == FactorVerificationStatus.VERIFIED

    # 5. Legitimate market move with NO corporate action remains distinct (reported by detect_unexplained_jumps, not factor mismatch)
    mkt_bars = [
        RawBar(date(2026, 5, 4), "MKTCO", Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), 1000, "INEMKT"),
        RawBar(date(2026, 5, 5), "MKTCO", Decimal("140"), Decimal("145"), Decimal("138"), Decimal("142"), 5000, "INEMKT"),
    ]
    mkt_res = adjust_prices_strict(mkt_bars, [], calendar=cal)
    assert mkt_res.excluded_symbols == {}
    assert mkt_res.factor_mismatches == ()
    assert mkt_res.factor_verifications == ()
    jumps, _ = detect_unexplained_jumps(mkt_res.adjusted_bars)
    assert len(jumps) == 1 and jumps[0].symbol == "MKTCO"
