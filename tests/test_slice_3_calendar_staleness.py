"""Slice 3 tests covering B1 (calendar/staleness), B4 (error_streak), B5 (UTC window), B6 (self-sign), B7 (OrderSide/ClockPort)."""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from trading_firm.adapters.calendar_yaml import load_market_calendar
from trading_firm.adapters.clock import FixedClock
from trading_firm.adapters.kill_switch_file import FileKillSwitchStore
from trading_firm.adapters.signing_ed25519 import Ed25519OwnerSigner
from trading_firm.agents.firm import TradingFirm
from trading_firm.bootstrap import LiveModeGuardError, build_control_plane, enforce_mode_safety
from trading_firm.config import load_config
from trading_firm.domain.calendar import (
    CalendarCoverageError,
    MarketCalendar,
    check_eod_freshness,
)
from trading_firm.domain.types import KillSwitchState
from trading_firm.domain.types import OrderSide as DomainOrderSide
from trading_firm.models.schemas import OrderSide as SchemaOrderSide

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CALENDAR_PATH = PROJECT_ROOT / "config" / "calendars" / "nse_eq.yaml"


def test_nse_calendar_weekend_holiday_early_close_and_coverage() -> None:
    cal = load_market_calendar(CALENDAR_PATH)
    assert cal.market_id == "NSE_EQ"
    assert cal.covers_range(date(2026, 12, 31), date(2027, 1, 30)) is True

    # Normal completed Friday session (15:45 IST = 10:15 UTC)
    fri_after = datetime(2026, 6, 12, 10, 15, tzinfo=UTC)
    assert cal.is_market_open(fri_after) is False
    assert cal.most_recent_completed_session(fri_after) == date(2026, 6, 12)
    ok, msg, exp = check_eod_freshness(
        latest_bar_date=date(2026, 6, 12), now_utc=fri_after, calendar=cal
    )
    assert ok is True and msg == "" and exp == date(2026, 6, 12)

    # Fresh over weekend (Sunday still expects Friday 2026-06-12)
    sun = datetime(2026, 6, 14, 12, 0, tzinfo=UTC)
    assert cal.is_market_open(sun) is False
    ok_wk, _, exp_wk = check_eod_freshness(
        latest_bar_date=date(2026, 6, 12), now_utc=sun, calendar=cal
    )
    assert ok_wk is True and exp_wk == date(2026, 6, 12)

    # Stale by weekend (Thursday bar checked on Monday after close)
    mon_after = datetime(2026, 6, 15, 10, 30, tzinfo=UTC)
    ok_st_wk, msg_wk, exp_mon = check_eod_freshness(
        latest_bar_date=date(2026, 6, 11), now_utc=mon_after, calendar=cal
    )
    assert ok_st_wk is False and "STALE_MARKET_DATA" in msg_wk and exp_mon == date(2026, 6, 15)

    # Stale across NSE holiday (2026-12-25 Christmas is closed; Dec 26 Sat -> Dec 24 bar is fresh)
    sat_xmas = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    assert cal.is_trading_day(date(2026, 12, 25)) is False
    assert cal.most_recent_completed_session(sat_xmas) == date(2026, 12, 24)
    ok_hol, _, _ = check_eod_freshness(
        latest_bar_date=date(2026, 12, 24), now_utc=sat_xmas, calendar=cal
    )
    assert ok_hol is True

    # Next session open skips weekend & Christmas
    assert cal.next_session_open(datetime(2026, 12, 24, 11, 0, tzinfo=UTC)).astimezone(UTC).date() == date(2026, 12, 28)
    # Market open during regular session (10:00 IST = 04:30 UTC)
    assert cal.is_market_open(datetime(2026, 6, 12, 4, 30, tzinfo=UTC)) is True
    # Before open same day -> next_session_open is today 09:15 IST (03:45 UTC)
    pre_open = datetime(2026, 6, 12, 3, 0, tzinfo=UTC)
    assert cal.next_session_open(pre_open) == datetime(2026, 6, 12, 3, 45, tzinfo=UTC)

    # Stale by 6 months (exact B1 bug: 2026-06-12 bar checked on 2026-12-31)
    dec31 = datetime(2026, 12, 31, 15, 0, tzinfo=UTC)
    ok_6m, msg_6m, exp_6m = check_eod_freshness(
        latest_bar_date=date(2026, 6, 12), now_utc=dec31, calendar=cal
    )
    assert ok_6m is False and "STALE_MARKET_DATA" in msg_6m and exp_6m == date(2026, 12, 31)

    # Early-close day completes at early close time instead of 15:30
    early_cal = MarketCalendar(
        market_id="NSE_EQ",
        timezone_name="Asia/Kolkata",
        regular_open="09:15",
        regular_close="15:30",
        coverage_start=date(2026, 1, 1),
        coverage_end=date(2027, 12, 31),
        early_closes={date(2026, 11, 9): "13:00"},
    )
    # At 13:05 IST (07:35 UTC) on early close day, session is already closed & completed
    early_done = datetime(2026, 11, 9, 7, 35, tzinfo=UTC)
    assert early_cal.is_market_open(early_done) is False
    assert early_cal.most_recent_completed_session(early_done) == date(2026, 11, 9)

    # Uncovered calendar window fails closed with CalendarCoverageError
    with pytest.raises(CalendarCoverageError):
        check_eod_freshness(
            latest_bar_date=date(2027, 12, 15),
            now_utc=datetime(2027, 12, 15, 12, 0, tzinfo=UTC),
            calendar=cal,
            lookahead_days=30,
        )


def test_firm_refuses_six_month_stale_data_and_sets_real_bar_timestamp(tmp_path: Path) -> None:
    from tests.fixtures.synthetic_market_data import seed_fixture_store

    cfg = load_config(PROJECT_ROOT)
    cfg.firm.db_path = str(tmp_path / "stale.db")
    cfg.firm.kill_switch_file = str(tmp_path / "ks.state")
    cfg.firm.audit_anchor_file = str(tmp_path / "anchor.jsonl")
    cfg.firm.allow_dev_self_sign = True
    seed_fixture_store(cfg.firm.db_path)

    # Exact B1 reproduction date: 2026-12-31 while latest bar is 2026-06-12
    stale_firm = TradingFirm(
        cfg,
        clock=FixedClock(datetime(2026, 12, 31, 15, 0, tzinfo=UTC)),
        enforce_non_synthetic=False,
    )
    cycle = stale_firm.run_cycle()
    assert cycle.status == "BLOCKED_STALE_DATA"
    assert cycle.proposed_approvals == []
    assert "STALE_MARKET_DATA" in cycle.daily_report_markdown

    # Fresh session: order data_timestamp equals actual bar close (2026-06-12 10:00 UTC), NOT now_utc (10:15 UTC)
    fresh_cfg = load_config(PROJECT_ROOT)
    fresh_cfg.firm.db_path = str(tmp_path / "fresh.db")
    fresh_cfg.firm.kill_switch_file = str(tmp_path / "ks2.state")
    fresh_cfg.firm.audit_anchor_file = str(tmp_path / "anchor2.jsonl")
    fresh_cfg.firm.allow_dev_self_sign = True
    seed_fixture_store(fresh_cfg.firm.db_path)
    fresh_now = datetime(2026, 6, 12, 10, 15, tzinfo=UTC)
    fresh_firm = TradingFirm(fresh_cfg, clock=FixedClock(fresh_now), enforce_non_synthetic=False)
    fresh_cycle = fresh_firm.run_cycle()
    assert fresh_cycle.status == "AWAITING_OWNER_APPROVAL"
    first_order = fresh_cycle.proposed_approvals[0].order
    assert first_order is not None
    expected_bar_close = fresh_firm.calendar.session_close_utc(date(2026, 6, 12))
    assert first_order.data_timestamp == expected_bar_close
    assert first_order.data_timestamp != fresh_now

    # Uncovered calendar blocks cycle cleanly
    tiny_cal = MarketCalendar(
        market_id="NSE_EQ",
        timezone_name="Asia/Kolkata",
        regular_open="09:15",
        regular_close="15:30",
        coverage_start=date(2026, 1, 1),
        coverage_end=date(2026, 6, 20),
    )
    uncovered = TradingFirm(
        fresh_cfg, clock=FixedClock(fresh_now), calendar=tiny_cal, enforce_non_synthetic=False
    )
    blocked_cal = uncovered.run_cycle()
    assert blocked_cal.status == "BLOCKED_CALENDAR_COVERAGE"
    assert blocked_cal.proposed_approvals == []


def test_b4_error_streak_and_b5_utc_window_survives_restart(tmp_path: Path) -> None:
    t0 = datetime(2026, 6, 12, 10, 15, tzinfo=UTC)
    clk1 = FixedClock(t0)
    cfg = load_config(PROJECT_ROOT)
    cfg.firm.db_path = str(tmp_path / "ks_utc.db")
    cfg.firm.kill_switch_file = str(tmp_path / "ks_utc.state")
    cfg.firm.audit_anchor_file = str(tmp_path / "anchor_utc.jsonl")
    cfg.firm.allow_dev_self_sign = True

    f1 = TradingFirm(cfg, clock=clk1)
    f1._kill_switch_trigger.record_execution_error("err1")
    f1._kill_switch_trigger.record_execution_error("err2")

    # B4: status API now surfaces real error_streak == 2 (not silently dropped to 0!)
    assert f1.get_status()["kill_switch"]["error_streak"] == 2
    assert f1.kill_switch.is_armed() is False

    # B5: simulate process restart 60s later (fresh TradingFirm + fresh monotonic origin)
    clk2 = FixedClock(t0 + timedelta(seconds=60))
    f2 = TradingFirm(cfg, clock=clk2)
    assert f2.get_status()["kill_switch"]["error_streak"] == 2
    # 3rd error inside 300s window trips kill switch across restart
    f2._kill_switch_trigger.record_execution_error("err3")
    assert f2.kill_switch.is_armed() is True

    # Reset and verify errors OLDER than 300s window do NOT trip after restart
    f2.owner_reset_kill_switch("reset")
    f2._kill_switch_trigger.record_execution_error("old1")
    f2._kill_switch_trigger.record_execution_error("old2")
    clk3 = FixedClock(t0 + timedelta(seconds=400))
    f3 = TradingFirm(cfg, clock=clk3)
    f3._kill_switch_trigger.record_execution_error("fresh1")
    assert f3.kill_switch.is_armed() is False
    assert f3.get_status()["kill_switch"]["error_streak"] == 1

    # Legacy file containing error_timestamps_mono is safely discarded (not parsed as UTC)
    ks_path = tmp_path / "legacy_ks.state"
    store = FileKillSwitchStore(ks_path)
    store.write(KillSwitchState(armed=False, source="normal"))
    ks_path.write_text('{"armed": false, "error_timestamps_mono": [12345.6]}', encoding="utf-8")
    loaded = store.read()
    assert loaded.error_timestamps_utc == ()


def test_b6_no_implicit_self_sign_and_signature_verified_before_decide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.fixtures.synthetic_market_data import seed_fixture_store

    # Default config refuses startup with neither public key nor explicit allow_dev_self_sign
    monkeypatch.delenv("TRADING_FIRM_OWNER_PUBLIC_KEY", raising=False)
    cfg = load_config(PROJECT_ROOT)
    cfg.firm.db_path = str(tmp_path / "b6.db")
    cfg.firm.kill_switch_file = str(tmp_path / "b6.state")
    cfg.firm.audit_anchor_file = str(tmp_path / "b6_anchor.jsonl")
    assert cfg.firm.allow_dev_self_sign is False
    with pytest.raises(LiveModeGuardError, match="TRADING_FIRM_OWNER_PUBLIC_KEY"):
        build_control_plane(cfg)

    # Live mode forbids allow_dev_self_sign=True
    monkeypatch.setenv("TRADING_FIRM_LIVE_CONFIRM", "I_ACCEPT_REAL_RISK")
    monkeypatch.setenv("TRADING_FIRM_OWNER_PUBLIC_KEY", Ed25519OwnerSigner.generate().public_key_base64())
    live_cfg = load_config(PROJECT_ROOT)
    live_cfg.firm.mode = "live"
    live_cfg.firm.live_acknowledged = True
    live_cfg.firm.allow_dev_self_sign = True
    live_cfg.risk_limits.enforce_market_hours = True
    live_cfg.risk_limits.require_owner_approval = True
    with pytest.raises(LiveModeGuardError, match="allow_dev_self_sign"):
        enforce_mode_safety(live_cfg)

    # Bad external Ed25519 signature must leave approval PENDING (NOT APPROVED!)
    owner = Ed25519OwnerSigner.generate()
    wrong = Ed25519OwnerSigner.generate()
    seed_fixture_store(cfg.firm.db_path)
    firm_ext = TradingFirm(
        cfg,
        owner_public_key_b64=owner.public_key_base64(),
        clock=FixedClock(datetime(2026, 6, 12, 10, 15, tzinfo=UTC)),
        enforce_non_synthetic=False,
    )
    cycle = firm_ext.run_cycle()
    first = cycle.proposed_approvals[0]
    from trading_firm.agents.control_view import to_domain_order

    assert first.order is not None
    now = firm_ext.control_plane.clock.now_utc()
    forged = wrong.sign_approval(
        approval_id=first.approval_id,
        order=to_domain_order(first.order),
        owner_id="owner",
        approved_at=now,
        valid_from=now,
        expires_at=now + timedelta(minutes=15),
        mode=firm_ext.control_plane.mode,
        account=firm_ext.control_plane.account_id,
    )
    forged_env = {
        "approval_id": forged.approval_id,
        "order_digest": forged.order_digest,
        "approved_by": forged.approved_by,
        "approved_at": forged.approved_at.isoformat(),
        "valid_from": forged.effective_valid_from.isoformat(),
        "expires_at": forged.expires_at.isoformat(),
        "owner_signature": forged.owner_signature,
        "mode": forged.mode,
        "account": forged.account,
    }
    with pytest.raises(PermissionError, match="Invalid owner approval signature"):
        firm_ext.owner_decide_approval(first.approval_id, approve=True, signed_approval=forged_env)
    still = firm_ext.approvals.get(first.approval_id)
    assert still is not None and still.status == "PENDING"

    # Explicit paper allow_dev_self_sign logs WARNING audit event dev_self_signed_approval
    monkeypatch.delenv("TRADING_FIRM_OWNER_PUBLIC_KEY", raising=False)
    cfg_dev = load_config(PROJECT_ROOT)
    cfg_dev.firm.db_path = str(tmp_path / "b6_dev.db")
    cfg_dev.firm.kill_switch_file = str(tmp_path / "b6_dev.state")
    cfg_dev.firm.audit_anchor_file = str(tmp_path / "b6_dev_anchor.jsonl")
    cfg_dev.firm.allow_dev_self_sign = True
    seed_fixture_store(cfg_dev.firm.db_path)
    f_dev = TradingFirm(
        cfg_dev,
        clock=FixedClock(datetime(2026, 6, 12, 10, 15, tzinfo=UTC)),
        enforce_non_synthetic=False,
    )
    c_dev = f_dev.run_cycle()
    f_dev.owner_decide_approval(c_dev.proposed_approvals[0].approval_id, approve=True)
    self_signed_events = [
        e for e in f_dev.audit_log.list_events(limit=200) if e.event_type == "dev_self_signed_approval"
    ]
    assert len(self_signed_events) == 1 and self_signed_events[0].severity == "WARNING"


def test_b7_single_orderside_enum_and_no_direct_clock_calls() -> None:
    assert SchemaOrderSide is DomainOrderSide
    targets = [
        PROJECT_ROOT / "src" / "trading_firm" / "control" / "approval_queue.py",
        PROJECT_ROOT / "src" / "trading_firm" / "control" / "budgets.py",
        PROJECT_ROOT / "src" / "trading_firm" / "agents" / "department.py",
    ]
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and (
                    (node.func.value.id == "datetime" and node.func.attr == "now")
                    or (node.func.value.id == "time" and node.func.attr == "monotonic")
                )
            ):
                raise AssertionError(f"{path.name}:{node.lineno}: inject ClockPort instead")
