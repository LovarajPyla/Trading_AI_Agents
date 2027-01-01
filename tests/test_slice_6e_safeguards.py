"""Slice 6e TDD regression tests for final PR #9 safety findings.

Covers:
1. Finding 1: Terminal-state CAS on mark_executed / mark_confirmed_rejected / mark_unknown
   and concurrent races (owner override vs FILLED/REJECTED recovery, dual recovery workers,
   competing terminal transitions).
2. Finding 2: Evidence integrity in OrderGate.owner_resolve_unknown() (never trust caller hash,
   require actual evidence content, validate SHA-256 format, detect post-resolution tampering).
3. Finding 3: Atomic owner override + HMAC-signed audit record in ONE SQLite transaction
   (plus durable transactional outbox + replay when audit store is separate), with crash injection
   at every persistence boundary.
4. Finding 4: Resilient recover_pending_approvals() handling CAS conflicts, re-reading latest
   durable state, never overwriting terminal states, isolating per-record failures, and returning
   explicit per-record outcomes and errors.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from trading_firm.adapters.audit_sqlite import SqliteAuditLog
from trading_firm.adapters.clock import FixedClock
from trading_firm.adapters.idempotency_sqlite import SqliteIdempotencyStore
from trading_firm.agents.control_view import to_domain_order
from trading_firm.agents.firm import TradingFirm
from trading_firm.bootstrap import build_control_plane
from trading_firm.config import load_config
from trading_firm.domain.market_data import DataProvenance, OhlcvBar, compute_bars_hash
from trading_firm.domain.types import (
    BrokerOrderLookupResult,
    BrokerOrderStatus,
    Fill,
    OrderSide,
)
from trading_firm.models.schemas import ActorType
from trading_firm.models.schemas import OrderRequest as SchemaOrderRequest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
VALID_EVIDENCE = '{"broker_ticket":"INC-6E-1","orders":[],"checked_at":"2026-12-31T10:00:00Z"}'


def _new_cp(tmp_path: Path, name: str = "s6e") -> tuple[Any, FixedClock, Path]:
    cfg = load_config(PROJECT_ROOT)
    db = tmp_path / f"{name}.db"
    cfg.firm.db_path = str(db)
    cfg.firm.kill_switch_file = str(tmp_path / f"{name}.ks")
    cfg.firm.audit_anchor_file = str(tmp_path / f"{name}.anc")
    cfg.firm.allow_dev_self_sign = True
    cfg.firm.initial_capital_inr = "10000000.00"
    cfg.risk_limits.max_orders_per_second = 50
    cfg.risk_limits.max_orders_per_day = 100
    clk = FixedClock(T0)
    cp = build_control_plane(cfg, clock=clk, known_symbols=frozenset({"ABC"}))
    cp.owner_handle.kill_switch_reset.reset(cp.owner_handle.actor, note="init")
    cp.reconciliation.set_expected_positions({})
    cp.order_gate.reconcile()
    return cp, clk, db


def _new_firm(tmp_path: Path, name: str = "f6e") -> tuple[TradingFirm, FixedClock, Path]:
    cfg = load_config(PROJECT_ROOT)
    db = tmp_path / f"{name}.db"
    cfg.firm.db_path = str(db)
    cfg.firm.kill_switch_file = str(tmp_path / f"{name}.ks")
    cfg.firm.audit_anchor_file = str(tmp_path / f"{name}.anc")
    cfg.firm.allow_dev_self_sign = True
    cfg.firm.initial_capital_inr = "10000000.00"
    cfg.risk_limits.max_orders_per_second = 50
    cfg.risk_limits.max_orders_per_day = 100
    clk = FixedClock(T0)
    firm = TradingFirm(cfg, clock=clk)
    firm.owner_reset_kill_switch("init")
    bars = [
        OhlcvBar(T0.date(), "ABC", Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), 1000, "INEABC")
    ]
    firm.data_store.load_ohlcv_bars(
        bars,
        DataProvenance("nse_udiff_bhavcopy", "https://example.test", T0, "raw", "lic", compute_bars_hash(bars), True, False),
    )
    firm.order_gate._known_symbols = frozenset({"ABC"})
    return firm, clk, db


def _schema_order(order_id: str, key: str) -> SchemaOrderRequest:
    return SchemaOrderRequest(
        order_id=order_id,
        idempotency_key=key,
        symbol="ABC",
        side=OrderSide.BUY,
        quantity=1,
        limit_price=100.0,
        last_price=100.0,
        data_timestamp=T0,
        reason="slice 6e safeguard test",
    )


def _fake_fill(order_id: str) -> Fill:
    return Fill(
        fill_id=f"fill_{order_id}",
        order_id=order_id,
        symbol="ABC",
        side=OrderSide.BUY,
        quantity=1,
        requested_price=Decimal("100"),
        fill_price=Decimal("100"),
        notional_inr=Decimal("100"),
        total_charges_inr=Decimal("0"),
        slippage_bps=Decimal("0"),
        filled_at=T0,
    )


# ---- Finding 1: Terminal-state CAS ----


def test_f1_terminal_states_cannot_be_overwritten(tmp_path: Path) -> None:
    cp, _clk, db = _new_cp(tmp_path, "f1_term")
    idem = SqliteIdempotencyStore(db)

    # OWNER_OVERRIDDEN_NOT_FILLED cannot be overwritten by mark_executed, mark_confirmed_rejected, or mark_unknown
    idem.try_claim("k_ov", "o_ov", T0)
    idem.mark_in_flight("k_ov", T0)
    idem.mark_unknown("k_ov")
    cp.order_gate.owner_resolve_unknown(
        cp.owner_handle.actor,
        "k_ov",
        confirm_not_filled=True,
        note="Checked desk",
        evidence_ref="ticket:1",
        evidence_payload=VALID_EVIDENCE,
    )
    with pytest.raises(ValueError):
        idem.mark_executed("k_ov", "f_stale", T0)
    with pytest.raises(ValueError):
        idem.mark_confirmed_rejected("k_ov", "stale_reject", T0)
    with pytest.raises(ValueError):
        idem.mark_unknown("k_ov")
    rec_ov = idem.get_record("k_ov")
    assert rec_ov is not None and rec_ov["status"] == "OWNER_OVERRIDDEN_NOT_FILLED"

    # EXECUTED cannot be overwritten by mark_confirmed_rejected or duplicate mark_executed
    idem.try_claim("k_ex", "o_ex", T0)
    idem.mark_in_flight("k_ex", T0)
    idem.mark_executed("k_ex", "f_real", T0)
    with pytest.raises(ValueError):
        idem.mark_confirmed_rejected("k_ex", "stale_reject", T0)
    with pytest.raises(ValueError):
        idem.mark_executed("k_ex", "f_dup", T0)
    with pytest.raises(ValueError):
        idem.mark_unknown("k_ex")
    rec_ex = idem.get_record("k_ex")
    assert rec_ex is not None and rec_ex["status"] == "EXECUTED" and rec_ex["fill_id"] == "f_real"

    # CONFIRMED_REJECTED cannot be overwritten by mark_executed or mark_unknown
    idem.try_claim("k_rj", "o_rj", T0)
    idem.mark_in_flight("k_rj", T0)
    idem.mark_confirmed_rejected("k_rj", "rms_reject", T0)
    with pytest.raises(ValueError):
        idem.mark_executed("k_rj", "f_late", T0)
    with pytest.raises(ValueError):
        idem.mark_unknown("k_rj")
    rec_rj = idem.get_record("k_rj")
    assert rec_rj is not None and rec_rj["status"] == "CONFIRMED_REJECTED"

    # mark_in_flight rejects non-CLAIMED states
    with pytest.raises(ValueError):
        idem.mark_in_flight("k_rj", T0)
    with pytest.raises(ValueError):
        idem.mark_in_flight("missing_key", T0)

    # Original idempotency keys are all preserved
    for k in ("k_ov", "k_ex", "k_rj"):
        assert idem.exists(k) is True


@pytest.mark.parametrize("broker_reply_status", [BrokerOrderStatus.FILLED, BrokerOrderStatus.REJECTED])
def test_f1_concurrent_owner_override_vs_recovery_preserves_single_winner(
    tmp_path: Path, broker_reply_status: BrokerOrderStatus
) -> None:
    cp, _clk, db = _new_cp(tmp_path, f"f1_race_{broker_reply_status.value}")
    idem = SqliteIdempotencyStore(db)
    idem.try_claim("k_race", "o_race", T0)
    idem.mark_in_flight("k_race", T0)
    idem.mark_unknown("k_race")

    if broker_reply_status == BrokerOrderStatus.FILLED:
        reply = BrokerOrderLookupResult("o_race", BrokerOrderStatus.FILLED, fill=_fake_fill("o_race"))
    else:
        reply = BrokerOrderLookupResult("o_race", BrokerOrderStatus.REJECTED, reason="broker_reject")
    cp.order_gate._broker.get_order_status = lambda _oid: reply  # type: ignore[method-assign]

    barrier = threading.Barrier(2)
    override_result: list[str] = []
    recovery_result: list[tuple[str, str]] = []

    def _override() -> None:
        barrier.wait()
        try:
            cp.order_gate.owner_resolve_unknown(
                cp.owner_handle.actor,
                "k_race",
                confirm_not_filled=True,
                note="Portal verified empty",
                evidence_ref="ticket:race",
                evidence_payload=VALID_EVIDENCE,
            )
            override_result.append("OWNER_OVERRIDDEN_NOT_FILLED")
        except ValueError:
            override_result.append("LOST_CAS")

    def _recover() -> None:
        barrier.wait()
        recovery_result.extend(cp.order_gate.resolve_unresolved_orders())

    t1 = threading.Thread(target=_override)
    t2 = threading.Thread(target=_recover)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    rec = idem.get_record("k_race")
    assert rec is not None
    winning = rec["status"]
    expected_rec = "EXECUTED" if broker_reply_status == BrokerOrderStatus.FILLED else "CONFIRMED_REJECTED"
    assert winning in ("OWNER_OVERRIDDEN_NOT_FILLED", expected_rec)
    if override_result == ["OWNER_OVERRIDDEN_NOT_FILLED"]:
        assert winning == "OWNER_OVERRIDDEN_NOT_FILLED"
        assert dict(recovery_result).get("k_race") in (None, "OWNER_OVERRIDDEN_NOT_FILLED")
    else:
        assert winning == expected_rec
        assert dict(recovery_result).get("k_race") == expected_rec
    assert idem.exists("k_race") is True


def test_f1_two_recovery_workers_and_competing_terminal_transitions(tmp_path: Path) -> None:
    cp, _clk, db = _new_cp(tmp_path, "f1_dual_rec")
    idem = SqliteIdempotencyStore(db)
    idem.try_claim("k_dual", "o_dual", T0)
    idem.mark_in_flight("k_dual", T0)
    idem.mark_unknown("k_dual")

    reply = BrokerOrderLookupResult("o_dual", BrokerOrderStatus.FILLED, fill=_fake_fill("o_dual"))
    cp.order_gate._broker.get_order_status = lambda _oid: reply  # type: ignore[method-assign]

    # Race two simultaneous recovery workers
    barrier = threading.Barrier(2)
    results: list[list[tuple[str, str]]] = [[], []]

    def _worker(idx: int) -> None:
        barrier.wait()
        results[idx] = cp.order_gate.resolve_unresolved_orders()

    t1 = threading.Thread(target=_worker, args=(0,))
    t2 = threading.Thread(target=_worker, args=(1,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    rec = idem.get_record("k_dual")
    assert rec is not None and rec["status"] == "EXECUTED"
    assert idem.list_unresolved() == []

    # Competing mark_executed vs mark_confirmed_rejected directly on SqliteIdempotencyStore
    idem.try_claim("k_comp", "o_comp", T0)
    idem.mark_in_flight("k_comp", T0)
    idem.mark_unknown("k_comp")
    b2 = threading.Barrier(2)
    wins: list[str] = []
    lock = threading.Lock()

    def _exec() -> None:
        b2.wait()
        try:
            idem.mark_executed("k_comp", "f_comp", T0)
            with lock:
                wins.append("EXECUTED")
        except ValueError:
            pass

    def _rej() -> None:
        b2.wait()
        try:
            idem.mark_confirmed_rejected("k_comp", "rej_comp", T0)
            with lock:
                wins.append("CONFIRMED_REJECTED")
        except ValueError:
            pass

    te = threading.Thread(target=_exec)
    tr = threading.Thread(target=_rej)
    te.start()
    tr.start()
    te.join()
    tr.join()
    assert len(wins) == 1
    comp_rec = idem.get_record("k_comp")
    assert comp_rec is not None and comp_rec["status"] == wins[0]


# ---- Finding 2: Evidence integrity ----


def test_f2_evidence_integrity_negative_cases_and_tamper_detection(tmp_path: Path) -> None:
    from trading_firm.domain.order_gate import verify_evidence_integrity

    cp, _clk, db = _new_cp(tmp_path, "f2_ev")
    idem = SqliteIdempotencyStore(db)
    idem.try_claim("k_ev", "o_ev", T0)
    idem.mark_in_flight("k_ev", T0)
    idem.mark_unknown("k_ev")

    # 1. Empty evidence content rejected
    with pytest.raises(ValueError, match="evidence_payload"):
        cp.order_gate.owner_resolve_unknown(
            cp.owner_handle.actor,
            "k_ev",
            confirm_not_filled=True,
            note="checked",
            evidence_ref="ticket:99",
            evidence_payload="   ",
        )

    # 2. Evidence reference without verifiable evidence content rejected
    with pytest.raises(ValueError, match="evidence_payload"):
        cp.order_gate.owner_resolve_unknown(
            cp.owner_handle.actor,
            "k_ev",
            confirm_not_filled=True,
            note="checked",
            evidence_ref="ticket:99",
        )

    # 3. Invalid SHA-256 format rejected
    with pytest.raises(ValueError, match="evidence_hash"):
        cp.order_gate.owner_resolve_unknown(
            cp.owner_handle.actor,
            "k_ev",
            confirm_not_filled=True,
            note="checked",
            evidence_ref="ticket:99",
            evidence_payload=VALID_EVIDENCE,
            evidence_hash="not-a-sha256",
        )

    # 4. Arbitrary valid-format SHA-256 hash that does NOT match content rejected
    with pytest.raises(ValueError, match="evidence_hash"):
        cp.order_gate.owner_resolve_unknown(
            cp.owner_handle.actor,
            "k_ev",
            confirm_not_filled=True,
            note="checked",
            evidence_ref="ticket:99",
            evidence_payload=VALID_EVIDENCE,
            evidence_hash="a" * 64,
        )

    # Record valid override (hash computed internally)
    expected_hash = hashlib.sha256(VALID_EVIDENCE.encode("utf-8")).hexdigest()
    got_hash = cp.order_gate.owner_resolve_unknown(
        cp.owner_handle.actor,
        "k_ev",
        confirm_not_filled=True,
        note="Verified absent",
        evidence_ref="ticket:99",
        evidence_payload=VALID_EVIDENCE,
    )
    assert got_hash == expected_hash

    rec = idem.get_record("k_ev")
    assert rec is not None
    assert rec["evidence_content"] == VALID_EVIDENCE
    assert rec["evidence_hash"] == expected_hash
    assert rec["broker_status"] != "NOT_FOUND"
    assert verify_evidence_integrity(rec["evidence_content"], rec["evidence_hash"]) is True

    # 5. Modified evidence after resolution detected
    assert verify_evidence_integrity(VALID_EVIDENCE + " ", rec["evidence_hash"]) is False
    assert verify_evidence_integrity(VALID_EVIDENCE, "bad-hash") is False

    # Audit event carries full evidence content + hash + broker_verified=False
    ev = [e for e in cp.audit_log.list_events(limit=20) if e.event_type == "owner_overrode_unknown_order"]
    assert len(ev) == 1
    assert ev[0].payload["broker_verified"] is False
    assert ev[0].payload["evidence_hash"] == expected_hash
    assert ev[0].payload["evidence_content"] == VALID_EVIDENCE


# ---- Finding 3: Atomic owner override + signed audit ----


def test_f3_crash_during_audit_rolls_back_owner_override_atomically(tmp_path: Path) -> None:
    cp, _clk, db = _new_cp(tmp_path, "f3_atomic")
    idem = SqliteIdempotencyStore(db)
    idem.try_claim("k_at", "o_at", T0)
    idem.mark_in_flight("k_at", T0)
    idem.mark_unknown("k_at")

    before_events = len(cp.audit_log.list_events(limit=100))

    # Inject crash inside audit append_on_connection AFTER UPDATE order_idempotency
    orig_append_conn = cp.audit_log.append_on_connection

    def _crash_audit(_conn: sqlite3.Connection, _event: Any) -> Any:
        raise RuntimeError("simulated crash before audit insert")

    cp.audit_log.append_on_connection = _crash_audit  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="simulated crash before audit insert"):
        cp.order_gate.owner_resolve_unknown(
            cp.owner_handle.actor,
            "k_at",
            confirm_not_filled=True,
            note="portal check",
            evidence_ref="ticket:at",
            evidence_payload=VALID_EVIDENCE,
        )

    # BOTH override AND audit record MUST be rolled back!
    rec = idem.get_record("k_at")
    assert rec is not None and rec["status"] == "UNKNOWN_EXECUTION"
    assert len(cp.audit_log.list_events(limit=100)) == before_events
    assert cp.audit_log.verify_integrity().ok is True

    # Now succeed after restoring append_on_connection, injecting crash ONLY at anchor publish (post-COMMIT)
    cp.audit_log.append_on_connection = orig_append_conn  # type: ignore[method-assign]
    orig_publish = cp.audit_log.publish_anchor

    def _crash_anchor(_anchor: Any) -> None:
        raise RuntimeError("simulated crash before anchor publish")

    cp.audit_log.publish_anchor = _crash_anchor  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="simulated crash before anchor publish"):
        cp.order_gate.owner_resolve_unknown(
            cp.owner_handle.actor,
            "k_at",
            confirm_not_filled=True,
            note="portal check",
            evidence_ref="ticket:at",
            evidence_payload=VALID_EVIDENCE,
        )

    # Override and signed SQLite audit event committed TOGETHER atomically
    rec_after = idem.get_record("k_at")
    assert rec_after is not None and rec_after["status"] == "OWNER_OVERRIDDEN_NOT_FILLED"
    evs = [e for e in cp.audit_log.list_events(limit=100) if e.event_type == "owner_overrode_unknown_order"]
    assert len(evs) == 1

    # Syncing the external anchor repairs the post-COMMIT crash gap cleanly
    cp.audit_log.publish_anchor = orig_publish  # type: ignore[method-assign]
    cp.audit_log.ensure_anchor_synced()
    assert cp.audit_log.verify_integrity().ok is True


def test_f3_separate_audit_db_uses_durable_transactional_outbox(tmp_path: Path) -> None:
    idem_db = tmp_path / "idem_only.db"
    audit_db = tmp_path / "audit_separate.db"
    clk = FixedClock(T0)
    idem = SqliteIdempotencyStore(idem_db)
    separate_audit = SqliteAuditLog(db_path=audit_db, signing_key=b"z" * 32, clock=clk)

    idem.try_claim("k_ob", "o_ob", T0)
    idem.mark_in_flight("k_ob", T0)
    idem.mark_unknown("k_ob")

    from trading_firm.domain.types import ActorRole, DomainEvent

    ev = DomainEvent(
        event_type="owner_overrode_unknown_order",
        actor_id="owner",
        actor_role=ActorRole.OWNER,
        payload={
            "idempotency_key": "k_ob",
            "decision": "OWNER_OVERRIDDEN_NOT_FILLED",
            "resolution_kind": "OWNER_OVERRIDE",
            "broker_verified": False,
        },
        severity="WARNING",
    )

    orig_append = separate_audit.append

    def _boom_append(_e: Any) -> Any:
        raise RuntimeError("separate audit DB unavailable")

    separate_audit.append = _boom_append  # type: ignore[method-assign]
    # Outbox persists durably even when external audit append fails!
    with pytest.raises(RuntimeError, match="separate audit DB unavailable"):
        idem.mark_owner_override_with_audit(
            "k_ob",
            evidence_ref="ticket:ob",
            evidence_hash=hashlib.sha256(VALID_EVIDENCE.encode("utf-8")).hexdigest(),
            evidence_content=VALID_EVIDENCE,
            resolved_by="owner",
            reason="manual check",
            at=T0,
            audit_log=separate_audit,
            audit_event=ev,
        )
    assert len(idem.list_pending_outbox()) == 1

    # Replaying outbox delivers the audit record exactly once and marks it FLUSHED
    separate_audit.append = orig_append  # type: ignore[method-assign]
    flushed = idem.flush_audit_outbox(separate_audit)
    assert flushed == 1
    assert idem.list_pending_outbox() == []
    assert len(separate_audit.list_events(limit=10)) == 1
    assert separate_audit.verify_integrity().ok is True


# ---- Finding 4: Recovery resilience ----


def test_f4_recovery_isolates_failures_handles_cas_conflicts_and_rereads_state(tmp_path: Path) -> None:
    firm, clk, db = _new_firm(tmp_path, "f4_res")
    idem = SqliteIdempotencyStore(db)
    now = clk.now_utc()

    # Record A: fails during approval update (simulated conflict/error)
    r_bad = _schema_order("o_bad", "k_bad")
    a_bad = firm.approvals.enqueue(kind="order", title="Bad", reason="t", order=r_bad)
    firm.approvals.decide(a_bad.approval_id, ActorType.OWNER, approve=True)
    firm.approvals.mark_execution_outcome(a_bad.approval_id, status="IN_FLIGHT")
    idem.claim_and_consume(idempotency_key="k_bad", order_id="o_bad", approval_id=a_bad.approval_id, order_digest="db", now=now)
    idem.mark_in_flight("k_bad", now)
    idem.mark_unknown("k_bad")

    # Record B: valid filled order that MUST still recover despite Record A failing!
    r_good = _schema_order("o_good", "k_good")
    a_good = firm.approvals.enqueue(kind="order", title="Good", reason="t", order=r_good)
    firm.approvals.decide(a_good.approval_id, ActorType.OWNER, approve=True)
    firm.approvals.mark_execution_outcome(a_good.approval_id, status="IN_FLIGHT")
    idem.claim_and_consume(idempotency_key="k_good", order_id="o_good", approval_id=a_good.approval_id, order_digest="dg", now=now)
    idem.mark_in_flight("k_good", now)
    firm.order_gate._broker.place_order(to_domain_order(r_good))

    # Record C: ambiguous order staying UNKNOWN_EXECUTION
    r_amb = _schema_order("o_amb", "k_amb")
    a_amb = firm.approvals.enqueue(kind="order", title="Amb", reason="t", order=r_amb)
    firm.approvals.decide(a_amb.approval_id, ActorType.OWNER, approve=True)
    firm.approvals.mark_execution_outcome(a_amb.approval_id, status="IN_FLIGHT")
    idem.claim_and_consume(idempotency_key="k_amb", order_id="o_amb", approval_id=a_amb.approval_id, order_digest="da", now=now)
    idem.mark_in_flight("k_amb", now)
    idem.mark_unknown("k_amb")

    orig_mark = firm.approvals.mark_execution_outcome

    def _fail_only_bad(approval_id: str, **kwargs: Any) -> Any:
        if approval_id == a_bad.approval_id:
            raise ValueError("Concurrent approval update conflict for bad item")
        return orig_mark(approval_id, **kwargs)

    firm.approvals.mark_execution_outcome = _fail_only_bad  # type: ignore[method-assign]

    report = firm.recover_pending_approvals_detailed()
    # Record A captured as conflict/error, NOT stopping Record B or C!
    assert "k_bad" in report.errors
    assert report.outcomes["k_good"] == "EXECUTED"
    assert report.outcomes["k_amb"] == "UNKNOWN_EXECUTION"

    item_good = firm.approvals.get(a_good.approval_id)
    item_amb = firm.approvals.get(a_amb.approval_id)
    assert item_good is not None and item_good.status == "EXECUTED" and item_good.fill is not None
    assert item_amb is not None and item_amb.status == "UNKNOWN_EXECUTION"
    assert idem.get_record("k_bad") is not None


def test_f4_multiworker_recover_pending_approvals_no_terminal_overwrite(tmp_path: Path) -> None:
    firm, clk, db = _new_firm(tmp_path, "f4_mw")
    idem = SqliteIdempotencyStore(db)
    now = clk.now_utc()

    r = _schema_order("o_mw", "k_mw")
    a = firm.approvals.enqueue(kind="order", title="MW", reason="t", order=r)
    firm.approvals.decide(a.approval_id, ActorType.OWNER, approve=True)
    firm.approvals.mark_execution_outcome(a.approval_id, status="IN_FLIGHT")
    idem.claim_and_consume(idempotency_key="k_mw", order_id="o_mw", approval_id=a.approval_id, order_digest="dmw", now=now)
    idem.mark_in_flight("k_mw", now)
    firm.order_gate._broker.place_order(to_domain_order(r))

    barrier = threading.Barrier(4)
    reports: list[Any] = []
    lock = threading.Lock()

    def _run() -> None:
        barrier.wait()
        rep = firm.recover_pending_approvals_detailed()
        with lock:
            reports.append(rep)

    threads = [threading.Thread(target=_run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(reports) == 4
    after = firm.approvals.get(a.approval_id)
    assert after is not None and after.status == "EXECUTED"
    rec = idem.get_record("k_mw")
    assert rec is not None and rec["status"] == "EXECUTED"


def test_f1_lookup_error_after_terminal_transition_reports_cas_conflict(tmp_path: Path) -> None:
    cp, _clk, db = _new_cp(tmp_path, "f1_lookup_cas")
    idem = SqliteIdempotencyStore(db)
    idem.try_claim("k_lc", "o_lc", T0)
    idem.mark_in_flight("k_lc", T0)
    idem.mark_unknown("k_lc")

    def _lookup_after_finalize(_oid: str) -> Any:
        # Simulate another worker finalizing the key while broker lookup is in flight
        idem.mark_executed("k_lc", "f_winner", T0)
        raise TimeoutError("late lookup timeout")

    cp.order_gate._broker.get_order_status = _lookup_after_finalize  # type: ignore[method-assign]
    outcomes = dict(cp.order_gate.resolve_unresolved_orders())
    assert outcomes["k_lc"] == "EXECUTED"
    events = [e for e in cp.audit_log.list_events(limit=20) if e.event_type == "order_recovery_cas_conflict"]
    assert len(events) == 1
    assert events[0].payload["winning_status"] == "EXECUTED"

