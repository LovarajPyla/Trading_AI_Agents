"""Comprehensive Phase 1 hardening tests covering all 10 review items."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from trading_firm.adapters.audit_anchor_file import AppendOnlyFileAnchor
from trading_firm.adapters.audit_sqlite import SqliteAuditLog
from trading_firm.adapters.broker_paper_decimal import DecimalPaperBroker
from trading_firm.adapters.clock import FixedClock
from trading_firm.adapters.idempotency_sqlite import (
    InMemoryIdempotencyStore,
    InMemoryUsedApprovalStore,
    SqliteIdempotencyStore,
    SqliteUsedApprovalStore,
)
from trading_firm.adapters.kill_switch_file import FileKillSwitchStore
from trading_firm.adapters.logging_json import SecretRedactingJsonFormatter, redact_text
from trading_firm.adapters.reconciliation import LedgerReconciliationAdapter
from trading_firm.adapters.secrets_env import EnvSecretProvider, MissingSecretError
from trading_firm.bootstrap import LiveModeGuardError, build_control_plane, enforce_mode_safety
from trading_firm.config import load_config
from trading_firm.domain.auth import ActorTokenService, ApprovalSigner, AuthenticationError
from trading_firm.domain.auto_trip import AUTO_TRIP_POLICIES
from trading_firm.domain.costs import (
    compute_india_equity_costs_decimal,
    resolve_cost_schedule,
    validate_cost_schedules,
)
from trading_firm.domain.kill_switch import KillSwitchService, KillSwitchTrippedError
from trading_firm.domain.order_gate import OrderGate, OrderRejectedError
from trading_firm.domain.types import (
    ActorRole,
    AutoTripAction,
    AutoTripRuleId,
    CostSchedule,
    DomainEvent,
    InstrumentType,
    KillSwitchState,
    OrderRequest,
    OrderSide,
    PermissionAction,
    RiskLimits,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
# Wednesday 10:30 IST = 05:00 UTC
IST_MARKET_OPEN_UTC = datetime(2026, 6, 10, 5, 0, tzinfo=UTC)


def _make_stack(
    tmp_path: Path,
    *,
    limits: RiskLimits | None = None,
    enforce_hours: bool = False,
    clock: FixedClock | None = None,
):
    clk = clock or FixedClock(IST_MARKET_OPEN_UTC)
    tokens = ActorTokenService(owner_key=b"owner-secret-key-01", agent_key=b"agent-secret-key-02")
    signer = ApprovalSigner(b"owner-approval-key-03")
    anchor = AppendOnlyFileAnchor(tmp_path / "anchors.jsonl")
    audit = SqliteAuditLog(
        db_path=tmp_path / "audit.db",
        signing_key=b"audit-signing-key-04",
        clock=clk,
        anchor_port=anchor,
    )
    ks_store = FileKillSwitchStore(tmp_path / "ks.state", enforce_strict_mode=True)
    ks_store.write(KillSwitchState(armed=False, source="normal"))
    ks = KillSwitchService(store=ks_store, clock=clk, token_service=tokens, audit_log=audit)

    cfg = load_config(PROJECT_ROOT)
    schedules = cfg.to_domain_cost_schedules()
    broker = DecimalPaperBroker(
        db_path=tmp_path / "broker.db",
        initial_capital_inr=Decimal("1000000.00"),
        cost_schedules=schedules,
        clock=clk,
    )
    idem = SqliteIdempotencyStore(tmp_path / "idem.db")
    used = SqliteUsedApprovalStore(tmp_path / "used.db")
    rec = LedgerReconciliationAdapter(clk)
    rec.reconcile_now({})

    now = clk.now_utc()
    owner = tokens.issue(
        actor_id="owner_1",
        role=ActorRole.OWNER,
        issued_at=now,
        ttl=timedelta(hours=12),
        scopes=frozenset(
            {
                PermissionAction.TRIGGER_KILL_SWITCH,
                PermissionAction.RESET_KILL_SWITCH,
                PermissionAction.CLOSE_ALL_POSITIONS,
                PermissionAction.APPROVE_ORDERS,
            }
        ),
        nonce="n-owner",
    )
    ceo = tokens.issue(
        actor_id="ceo_1",
        role=ActorRole.CEO,
        issued_at=now,
        ttl=timedelta(hours=12),
        scopes=frozenset({PermissionAction.TRIGGER_KILL_SWITCH, PermissionAction.ASSIGN_TASKS}),
        nonce="n-ceo",
    )
    control = tokens.issue(
        actor_id="control_layer",
        role=ActorRole.CONTROL_LAYER,
        issued_at=now,
        ttl=timedelta(days=7),
        scopes=frozenset({PermissionAction.TRIGGER_KILL_SWITCH}),
        nonce="n-ctrl",
    )

    lim = limits or RiskLimits(enforce_market_hours=enforce_hours)
    gate = OrderGate(
        broker=broker,
        kill_switch_reader=ks.reader,
        kill_switch_trigger=ks.triggerer,
        control_actor=control,
        token_service=tokens,
        approval_signer=signer,
        used_approvals=used,
        idempotency_store=idem,
        reconciliation=rec,
        audit_log=audit,
        clock=clk,
        limits=lim,
        known_symbols=frozenset({"RELIANCE", "TCS", "INFY"}),
    )
    return {
        "clock": clk,
        "tokens": tokens,
        "signer": signer,
        "anchor": anchor,
        "audit": audit,
        "ks_store": ks_store,
        "ks": ks,
        "broker": broker,
        "idem": idem,
        "used": used,
        "rec": rec,
        "owner": owner,
        "ceo": ceo,
        "control": control,
        "gate": gate,
        "schedules": schedules,
    }


def _order(clk: FixedClock, **kw) -> OrderRequest:
    defaults = dict(
        order_id="ord_1",
        idempotency_key="idem_1",
        symbol="RELIANCE",
        side=OrderSide.BUY,
        quantity=10,
        limit_price=Decimal("2000.00"),
        last_price=Decimal("2000.00"),
        reference_close=Decimal("2000.00"),
        stop_loss_price=Decimal("1900.00"),
        data_timestamp=clk.now_utc(),
    )
    defaults.update(kw)
    return OrderRequest(**defaults)


def test_authenticated_actors_and_split_kill_switch(tmp_path: Path) -> None:
    s = _make_stack(tmp_path)
    # Keys must be distinct
    with pytest.raises(ValueError, match="distinct"):
        ActorTokenService(owner_key=b"same", agent_key=b"same")

    # Non-owner cannot be granted OWNER-only scopes
    with pytest.raises(AuthenticationError):
        s["tokens"].issue(
            actor_id="bad_ceo",
            role=ActorRole.CEO,
            issued_at=s["clock"].now_utc(),
            ttl=timedelta(hours=1),
            scopes=frozenset({PermissionAction.RESET_KILL_SWITCH}),
            nonce="x",
        )

    # Split ISP views: Reader has no trigger/reset; Trigger has no reset
    assert not hasattr(s["ks"].reader, "trigger")
    assert not hasattr(s["ks"].reader, "reset")
    assert not hasattr(s["ks"].triggerer, "reset")
    assert hasattr(s["ks"].resetter, "reset")

    # CEO can trigger, cannot reset
    s["ks"].triggerer.trigger(s["ceo"], "CEO stop", source="ceo")
    assert s["ks"].reader.is_armed() is True
    with pytest.raises(KillSwitchTrippedError):
        s["ks"].reader.ensure_disarmed("op")
    with pytest.raises(AuthenticationError):
        s["ks"].resetter.reset(s["ceo"], "try reset")

    # Forged signature rejected even if role claims OWNER
    forged = replace(s["owner"], signature="0" * 64)
    with pytest.raises(AuthenticationError):
        s["ks"].resetter.reset(forged, "forged reset")

    # Expired owner token rejected
    s["clock"].advance(13 * 3600)
    with pytest.raises(AuthenticationError, match="expired"):
        s["ks"].resetter.reset(s["owner"], "expired reset")


def test_approved_order_signature_expiry_and_single_use(tmp_path: Path) -> None:
    s = _make_stack(tmp_path)
    clk = s["clock"]
    now = clk.now_utc()
    order = _order(clk)
    approved = s["signer"].sign(
        approval_id="apr_once",
        order=order,
        owner_id="owner_primary",
        approved_at=now,
        expires_at=now + timedelta(minutes=30),
    )

    # Tampered order field invalidates digest & fails
    tampered = replace(approved, order=replace(order, quantity=99))
    with pytest.raises(OrderRejectedError, match="digest"):
        s["gate"].execute(tampered)

    # Tampered signature fails
    bad_sig = replace(approved, owner_signature="deadbeef")
    with pytest.raises(OrderRejectedError, match="signature"):
        s["gate"].execute(bad_sig)

    # Valid execute succeeds once
    fill = s["gate"].execute(approved)
    assert fill.quantity == 10
    assert isinstance(fill.fill_price, Decimal)

    # Replaying SAME approval_id with new order idempotency key is rejected (single-use)
    order2 = _order(clk, order_id="ord_2", idempotency_key="idem_2")
    reused = s["signer"].sign(
        approval_id="apr_once",
        order=order2,
        owner_id="owner_primary",
        approved_at=now,
        expires_at=now + timedelta(minutes=30),
    )
    with pytest.raises(OrderRejectedError, match="already consumed"):
        s["gate"].execute(reused)

    # Expired ApprovedOrder rejected
    order3 = _order(clk, order_id="ord_3", idempotency_key="idem_3")
    exp = s["signer"].sign(
        approval_id="apr_exp",
        order=order3,
        owner_id="owner_primary",
        approved_at=now,
        expires_at=now + timedelta(minutes=5),
    )
    clk.advance(600)
    with pytest.raises(OrderRejectedError, match="expired"):
        s["gate"].execute(exp)

    # Future-dated ApprovedOrder rejected
    order4 = _order(clk, order_id="ord_4", idempotency_key="idem_4")
    fut = s["signer"].sign(
        approval_id="apr_fut",
        order=order4,
        owner_id="owner_primary",
        approved_at=clk.now_utc() + timedelta(minutes=5),
        expires_at=clk.now_utc() + timedelta(minutes=15),
    )
    with pytest.raises(OrderRejectedError, match="future"):
        s["gate"].execute(fut)


def test_sqlite_idempotency_persists_across_restart(tmp_path: Path) -> None:
    s1 = _make_stack(tmp_path)
    now = s1["clock"].now_utc()
    ord1 = _order(s1["clock"], idempotency_key="persist_key_1")
    apr1 = s1["signer"].sign(
        approval_id="apr_p1", order=ord1, owner_id="o", approved_at=now, expires_at=now + timedelta(hours=1)
    )
    s1["gate"].execute(apr1)

    # Re-create brand new gate against SAME SQLite idempotency file
    s2 = _make_stack(tmp_path)
    ord_dup = _order(s2["clock"], order_id="ord_dup", idempotency_key="persist_key_1")
    apr2 = s2["signer"].sign(
        approval_id="apr_p2", order=ord_dup, owner_id="o", approved_at=now, expires_at=now + timedelta(hours=1)
    )
    with pytest.raises(OrderRejectedError, match="Duplicate"):
        s2["gate"].execute(apr2)

    # Also cover in-memory fakes
    mem_i = InMemoryIdempotencyStore()
    assert mem_i.try_claim("k", "o", now) is True
    assert mem_i.try_claim("k", "o", now) is False
    mem_i.release("k")
    assert mem_i.exists("k") is False
    mem_i.try_claim("k", "o", now)
    mem_i.mark_executed("k", "f1", now)
    mem_i.release("k")
    assert mem_i.exists("k") is True

    mem_u = InMemoryUsedApprovalStore()
    assert mem_u.try_consume("a", "d", now) is True
    assert mem_u.is_used("a") is True
    assert mem_u.try_consume("a", "d", now) is False


def test_kill_switch_file_permissions_symlink_and_rolling_error_window(tmp_path: Path) -> None:
    s = _make_stack(tmp_path)
    ks_path = s["ks_store"].state_path
    mode = stat.S_IMODE(os.stat(ks_path).st_mode)
    assert mode == 0o600

    # Loosening perms to 0644 fails closed!
    os.chmod(ks_path, 0o644)
    st = s["ks"].reader.get_state()
    assert st.armed is True and st.source == "fail_closed"
    os.chmod(ks_path, 0o600)
    assert s["ks"].reader.is_armed() is False

    # Symlink fails closed!
    target = tmp_path / "real.state"
    target.write_text(ks_path.read_text(), encoding="utf-8")
    os.chmod(target, 0o600)
    ks_path.unlink()
    ks_path.symlink_to(target)
    assert s["ks"].reader.get_state().source == "fail_closed"
    ks_path.unlink()
    s["ks_store"].write(KillSwitchState(armed=False, source="normal"))

    # Rolling monotonic error window: 2 errors, wait 400s (>300s window), 1 more error -> does NOT trip
    s["ks"].triggerer.record_execution_error("err1")
    s["ks"].triggerer.record_execution_error("err2")
    s["clock"].advance(400)
    assert s["ks"].triggerer.record_execution_error("err3") is None
    assert s["ks"].reader.is_armed() is False
    # 2 more within 300s -> hits 3 in window -> TRIPS!
    s["ks"].triggerer.record_execution_error("err4")
    tripped = s["ks"].triggerer.record_execution_error("err5")
    assert tripped is not None and tripped.armed is True


def test_audit_log_hmac_signing_and_external_anchor_detects_rewrite_and_truncation(tmp_path: Path) -> None:
    s = _make_stack(tmp_path)
    audit = s["audit"]
    for i in range(4):
        audit.append(DomainEvent("ev", "owner_1", ActorRole.OWNER, {"i": i}))

    rep = audit.verify_integrity()
    assert rep.ok is True and rep.entry_count == 4 and rep.anchored_seq == 4

    # Wrong signing key fails verification
    wrong = SqliteAuditLog(
        db_path=audit.db_path, signing_key=b"wrong-key", clock=s["clock"], anchor_port=s["anchor"]
    )
    assert wrong.verify_integrity().ok is False

    # Drop triggers, DELETE tail row (truncation) -> external anchor catches it!
    conn = sqlite3.connect(str(audit.db_path))
    conn.execute("DROP TRIGGER signed_audit_no_delete")
    conn.execute("DELETE FROM signed_audit_events WHERE seq = 4")
    conn.commit()
    conn.close()

    rep_trunc = audit.verify_integrity()
    assert rep_trunc.ok is False
    assert "truncated" in rep_trunc.detail

    # Anchor file mode must be 0o600
    assert stat.S_IMODE(os.stat(s["anchor"].anchor_path).st_mode) == 0o600


def test_extra_risk_checks_hours_bands_max_value_reconcile_and_auto_trip(tmp_path: Path) -> None:
    # 1. Market hours (enabled): Wednesday 10:30 IST passes, Sunday & holiday & 16:00 IST fail
    s = _make_stack(
        tmp_path,
        limits=RiskLimits(
            enforce_market_hours=True,
            holidays=frozenset({date(2026, 6, 10)}),
            max_order_value_inr=Decimal("25000.00"),
            price_bands_pct={"RELIANCE": Decimal("2.0")},
        ),
    )
    clk = s["clock"]
    now = clk.now_utc()
    ord_ok = _order(clk, quantity=10, limit_price=Decimal("2000"), last_price=Decimal("2000"))
    apr_ok = s["signer"].sign(
        approval_id="a1", order=ord_ok, owner_id="o", approved_at=now, expires_at=now + timedelta(hours=1)
    )
    res_hol = s["gate"].validate(apr_ok)
    assert res_hol.allowed is False and not res_hol.checks["OUTSIDE_MARKET_HOURS"]

    # Next day (Thu 2026-06-11 10:30 IST) -> refresh reconciliation & pass market hours
    clk.set_now(datetime(2026, 6, 11, 5, 0, tzinfo=UTC))
    s["gate"].reconcile()
    ord_thu = _order(clk, quantity=10, limit_price=Decimal("2000"), last_price=Decimal("2000"))
    apr_thu = s["signer"].sign(
        approval_id="a2", order=ord_thu, owner_id="o", approved_at=clk.now_utc(), expires_at=clk.now_utc() + timedelta(hours=1)
    )
    assert s["gate"].validate(apr_thu).allowed is True

    # Weekend rejected
    clk.set_now(datetime(2026, 6, 13, 5, 0, tzinfo=UTC))
    s["gate"].reconcile()
    apr_wk = s["signer"].sign(
        approval_id="a3", order=_order(clk), owner_id="o", approved_at=clk.now_utc(), expires_at=clk.now_utc() + timedelta(hours=1)
    )
    assert not s["gate"].validate(apr_wk).checks["OUTSIDE_MARKET_HOURS"]

    # Back to Thursday 16:00 IST (10:30 UTC) -> outside session
    clk.set_now(datetime(2026, 6, 11, 10, 30, tzinfo=UTC))
    s["gate"].reconcile()
    apr_late = s["signer"].sign(
        approval_id="a4", order=_order(clk), owner_id="o", approved_at=clk.now_utc(), expires_at=clk.now_utc() + timedelta(hours=1)
    )
    assert not s["gate"].validate(apr_late).checks["OUTSIDE_MARKET_HOURS"]

    # Price band violation (±2% on RELIANCE from reference_close=2000 -> 2060 outside [1960, 2040])
    clk.set_now(datetime(2026, 6, 11, 5, 0, tzinfo=UTC))
    s["gate"].reconcile()
    ord_band = _order(clk, limit_price=Decimal("2060"), last_price=Decimal("2050"), reference_close=Decimal("2000"))
    apr_band = s["signer"].sign(
        approval_id="a5", order=ord_band, owner_id="o", approved_at=clk.now_utc(), expires_at=clk.now_utc() + timedelta(hours=1)
    )
    res_band = s["gate"].validate(apr_band)
    assert not res_band.checks["PRICE_BAND_VIOLATION"]
    assert AutoTripRuleId.PRICE_BAND_VIOLATION not in res_band.trip_rules  # REJECT_ONLY policy

    # Max single order value violation (15 * 2000 = 30,000 > 25,000)
    ord_val = _order(clk, quantity=15, limit_price=Decimal("2000"), last_price=Decimal("2000"))
    apr_val = s["signer"].sign(
        approval_id="a6", order=ord_val, owner_id="o", approved_at=clk.now_utc(), expires_at=clk.now_utc() + timedelta(hours=1)
    )
    res_val = s["gate"].validate(apr_val)
    assert not res_val.checks["MAX_ORDER_VALUE"]

    # Reconciliation stale -> triggers auto-trip policy
    clk.advance(4000)
    ord_st = _order(clk, data_timestamp=clk.now_utc())
    apr_st = s["signer"].sign(
        approval_id="a7", order=ord_st, owner_id="o", approved_at=clk.now_utc(), expires_at=clk.now_utc() + timedelta(hours=1)
    )
    with pytest.raises(OrderRejectedError, match="reconciliation stale"):
        s["gate"].execute(apr_st)
    assert s["ks"].reader.is_armed() is True
    assert AUTO_TRIP_POLICIES[AutoTripRuleId.RECONCILIATION_STALE].action == AutoTripAction.TRIP_KILL_SWITCH

    # Reset with a freshly issued Owner token and verify position mismatch triggers auto-trip
    fresh_owner = s["tokens"].issue(
        actor_id="owner_1",
        role=ActorRole.OWNER,
        issued_at=clk.now_utc(),
        ttl=timedelta(hours=1),
        scopes=frozenset({PermissionAction.RESET_KILL_SWITCH}),
        nonce="n-owner-reset",
    )
    s["ks"].resetter.reset(fresh_owner, "reset")
    s["rec"].set_expected_positions({"RELIANCE": 99})
    ok, mismatches = s["gate"].reconcile()
    assert ok is False and mismatches
    assert s["ks"].reader.is_armed() is True


def test_order_gate_close_all_and_full_risk_branches(tmp_path: Path) -> None:
    s = _make_stack(tmp_path, limits=RiskLimits(max_orders_per_second=1, max_orders_per_day=2, enforce_market_hours=False))
    clk = s["clock"]
    now = clk.now_utc()

    # F&O, unknown symbol, non-positive qty, stale data, price deviation, position cap, leverage, risk/trade, short sell
    for aid, kw, expected_rule in [
        ("r1", {"instrument_type": InstrumentType.FUTURES}, "INSTRUMENT_BANNED"),
        ("r2", {"symbol": "NOPE"}, "UNKNOWN_SYMBOL"),
        ("r3", {"quantity": 0}, "INVALID_QTY_PRICE"),
        ("r4", {"data_timestamp": now - timedelta(days=5)}, "STALE_MARKET_DATA"),
        ("r5", {"limit_price": Decimal("2300"), "last_price": Decimal("2000")}, "PRICE_DEVIATION"),
        ("r6", {"quantity": 60, "stop_loss_price": Decimal("1990")}, "POSITION_CAP"),
        ("r7", {"quantity": 40, "stop_loss_price": Decimal("1800")}, "RISK_PER_TRADE"),
        ("r8", {"side": OrderSide.SELL, "quantity": 5}, "NO_SHORT_SELL"),
    ]:
        o = _order(clk, order_id=f"o_{aid}", idempotency_key=f"i_{aid}", **kw)
        a = s["signer"].sign(approval_id=aid, order=o, owner_id="o", approved_at=now, expires_at=now + timedelta(hours=1))
        res = s["gate"].validate(a)
        assert res.checks[expected_rule] is False, f"Expected {expected_rule} failure for {aid}"

    # Execute 1 valid buy -> then test OPS limit (1/s)
    o_ok = _order(clk, order_id="ok1", idempotency_key="ik1", quantity=5, stop_loss_price=None)
    a_ok = s["signer"].sign(approval_id="ap_ok1", order=o_ok, owner_id="o", approved_at=now, expires_at=now + timedelta(hours=1))
    s["gate"].execute(a_ok)

    o_ops = _order(clk, order_id="ok2", idempotency_key="ik2", quantity=1)
    a_ops = s["signer"].sign(approval_id="ap_ok2", order=o_ops, owner_id="o", approved_at=now, expires_at=now + timedelta(hours=1))
    assert s["gate"].validate(a_ops).checks["RATE_LIMIT_OPS"] is False

    # Advance >1s, execute 2nd -> hits daily cap (2)
    clk.advance(2.0)
    assert s["gate"].execute(a_ops).quantity == 1
    o_day = _order(clk, order_id="ok3", idempotency_key="ik3", quantity=1)
    a_day = s["signer"].sign(approval_id="ap_ok3", order=o_day, owner_id="o", approved_at=clk.now_utc(), expires_at=clk.now_utc() + timedelta(hours=1))
    assert s["gate"].validate(a_day).checks["RATE_LIMIT_DAILY"] is False

    # Close all requires Owner + exact confirmation phrase
    with pytest.raises(AuthenticationError):
        s["gate"].close_all_positions(s["ceo"], "CONFIRM CLOSE ALL")
    with pytest.raises(ValueError, match="CONFIRM CLOSE ALL"):
        s["gate"].close_all_positions(s["owner"], "nope")
    fills = s["gate"].close_all_positions(s["owner"], "CONFIRM CLOSE ALL")
    assert len(fills) == 1
    assert s["gate"].get_snapshot().positions == ()


def test_dated_cost_schedules_and_exact_decimal_math() -> None:
    cfg = load_config(PROJECT_ROOT)
    schedules = cfg.to_domain_cost_schedules()
    s_old = resolve_cost_schedule(date(2024, 9, 30), schedules)
    s_new = resolve_cost_schedule(date(2024, 10, 1), schedules)
    assert s_old.name == "nse_delivery_2020_2024q3"
    assert s_new.name == "nse_delivery_2024q4_onward"
    assert s_new.exchange_txn_pct < s_old.exchange_txn_pct

    # Out-of-range date fails loudly
    with pytest.raises(ValueError, match="No cost schedule"):
        resolve_cost_schedule(date(2010, 1, 1), schedules)

    # Gap & overlap validation
    c1 = CostSchedule("a", date(2024, 1, 1), date(2024, 6, 30), Decimal("0"), Decimal("0"), Decimal("0.1"), Decimal("0.1"), Decimal("0.003"), Decimal("0.0001"), Decimal("0.015"), Decimal("18"), Decimal("10"))
    c_gap = replace(c1, name="b", effective_from=date(2024, 7, 2), effective_to=None)
    c_ov = replace(c1, name="c", effective_from=date(2024, 6, 15), effective_to=None)
    with pytest.raises(ValueError, match="gap"):
        validate_cost_schedules([c1, c_gap])
    with pytest.raises(ValueError, match="overlaps"):
        validate_cost_schedules([c1, c_ov])

    bd_buy = compute_india_equity_costs_decimal(Decimal("100000.00"), OrderSide.BUY, s_new)
    bd_sell = compute_india_equity_costs_decimal(Decimal("100000.00"), OrderSide.SELL, s_new)
    assert bd_buy.stamp_duty == Decimal("15.0000")
    assert bd_sell.stamp_duty == Decimal("0.0000")
    assert isinstance(bd_buy.total_charges, Decimal)


def test_live_mode_guard_bootstrap_and_secret_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = load_config(PROJECT_ROOT)
    # Paper mode boots cleanly when allow_dev_self_sign=True is explicitly opted in
    cfg_paper = cfg.model_copy(deep=True)
    cfg_paper.firm.allow_dev_self_sign = True
    cp = build_control_plane(
        cfg_paper,
        clock=FixedClock(IST_MARKET_OPEN_UTC),
        known_symbols=frozenset({"RELIANCE"}),
        db_path=tmp_path / "cp.db",
        kill_switch_path=tmp_path / "cp.ks",
        anchor_path=tmp_path / "cp.anc",
    )
    assert cp.audit_log.verify_integrity().ok is True

    # Live mode refuses without live_acknowledged + env confirmation
    cfg_live = cfg.model_copy(deep=True)
    cfg_live.firm.mode = "live"
    with pytest.raises(LiveModeGuardError, match="live_acknowledged"):
        enforce_mode_safety(cfg_live)
    cfg_live.firm.live_acknowledged = True
    monkeypatch.delenv("TRADING_FIRM_LIVE_CONFIRM", raising=False)
    with pytest.raises(LiveModeGuardError, match="TRADING_FIRM_LIVE_CONFIRM"):
        enforce_mode_safety(cfg_live)

    # EnvSecretProvider never falls back silently when dev ephemeral is False
    monkeypatch.delenv("NONEXISTENT_SECRET_XYZ", raising=False)
    with pytest.raises(MissingSecretError):
        EnvSecretProvider(allow_dev_ephemeral=False).get_secret("NONEXISTENT_SECRET_XYZ")

    # Logger redacts known secrets and credential patterns
    fmt = SecretRedactingJsonFormatter(known_secrets=["my_ultra_secret_987"])
    rec = logging.LogRecord(
        name="firm",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Header Bearer abcd1234efgh5678 and key my_ultra_secret_987 and sk-1234567890abcdef",
        args=(),
        exc_info=None,
    )
    out = fmt.format(rec)
    parsed = json.loads(out)
    assert "my_ultra_secret_987" not in parsed["message"]
    assert "abcd1234efgh5678" not in parsed["message"]
    assert "sk-1234567890abcdef" not in parsed["message"]
    assert "[REDACTED]" in redact_text("api_key=supersecret")
