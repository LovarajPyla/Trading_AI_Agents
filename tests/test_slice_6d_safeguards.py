"""Slice 6d TDD regression tests for PR #9 safety findings.

Covers:
1. Conditional, concurrency-safe ApprovalQueue transitions & full crash-injection recovery
   (including pre-claim APPROVED approvals with no order_idempotency row).
2. Owner override of UNKNOWN_EXECUTION requires independently recorded evidence_ref/hash,
   sets OWNER_OVERRIDDEN_NOT_FILLED (never falsifying broker_status='NOT_FOUND'), keeps the
   original idempotency_key permanently blocked, and requires a fresh approval to re-submit.
3. SQLite migration fails closed with actionable diagnostic on pre-existing duplicate order_ids.
4. Multi-process race test for SqliteIdempotencyStore.claim_and_consume().
"""

from __future__ import annotations

import hashlib
import multiprocessing
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from trading_firm.adapters.audit_sqlite import SqliteAuditLog
from trading_firm.adapters.broker_paper_decimal import DecimalPaperBroker
from trading_firm.adapters.clock import FixedClock
from trading_firm.adapters.idempotency_sqlite import SqliteIdempotencyStore
from trading_firm.agents.control_view import to_domain_order
from trading_firm.agents.firm import TradingFirm
from trading_firm.bootstrap import build_control_plane
from trading_firm.config import load_config
from trading_firm.control.approval_queue import ApprovalQueue
from trading_firm.domain.market_data import DataProvenance, OhlcvBar, compute_bars_hash
from trading_firm.domain.order_gate import OrderRejectedError
from trading_firm.domain.types import (
    BrokerOrderLookupResult,
    BrokerOrderStatus,
    OrderRequest,
    OrderSide,
)
from trading_firm.models.schemas import ActorType
from trading_firm.models.schemas import OrderRequest as SchemaOrderRequest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)


def _new_firm(tmp_path: Path, name: str = "s6d") -> tuple[TradingFirm, FixedClock, Path]:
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
        reason="slice 6d safeguard test",
    )


def _sign(cp: Any, clk: FixedClock, order: OrderRequest, approval_id: str) -> Any:
    now = clk.now_utc()
    return cp.owner_handle.approval_signer.sign_approval(
        approval_id=approval_id,
        order=order,
        owner_id=cp.owner_handle.actor.identity.actor_id,
        approved_at=now,
        valid_from=now,
        expires_at=now + timedelta(minutes=15),
        mode=cp.mode,
        account=cp.account_id,
    )


def _mp_claim_worker(
    db_path: str,
    barrier: Any,
    idem_key: str,
    order_id: str,
    approval_id: str,
    result_queue: Any,
) -> None:
    store = SqliteIdempotencyStore(Path(db_path))
    barrier.wait()
    ok, reason = store.claim_and_consume(
        idempotency_key=idem_key,
        order_id=order_id,
        approval_id=approval_id,
        order_digest="digest_mp",
        now=T0,
    )
    result_queue.put((ok, reason))


# ---- Safeguard 1: Conditional transitions & full crash-injection recovery ----


def test_approval_queue_rejects_invalid_and_terminal_transitions(tmp_path: Path) -> None:
    db = tmp_path / "aq.db"
    audit = SqliteAuditLog(db_path=db, signing_key=b"k" * 32, clock=FixedClock(T0))
    q = ApprovalQueue(db, audit, clock=FixedClock(T0))
    item = q.enqueue(kind="order", title="Buy ABC", reason="test", order=_schema_order("o1", "k1"))

    # Cannot jump PENDING -> EXECUTED directly
    with pytest.raises(ValueError, match="Invalid approval transition"):
        q.mark_execution_outcome(item.approval_id, status="EXECUTED")

    # Concurrent decide() allows exactly one winner
    winners: list[str] = []
    losers: list[str] = []
    barrier = threading.Barrier(6)
    lock = threading.Lock()

    def _race_decide() -> None:
        barrier.wait()
        try:
            q.decide(item.approval_id, ActorType.OWNER, approve=True, note="race")
            with lock:
                winners.append("ok")
        except ValueError:
            with lock:
                losers.append("err")

    threads = [threading.Thread(target=_race_decide) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(winners) == 1
    assert len(losers) == 5

    # Cannot overwrite terminal EXECUTED back to BLOCKED or IN_FLIGHT
    q.mark_execution_outcome(item.approval_id, status="IN_FLIGHT")
    q.mark_execution_outcome(item.approval_id, status="EXECUTED")
    with pytest.raises(ValueError, match="Invalid approval transition"):
        q.mark_execution_outcome(item.approval_id, status="BLOCKED")
    with pytest.raises(ValueError, match="Invalid approval transition"):
        q.mark_execution_outcome(item.approval_id, status="IN_FLIGHT")

    # Missing approval_id raises KeyError
    with pytest.raises(KeyError):
        q.mark_execution_outcome("nonexistent_apr", status="BLOCKED")


def test_recover_pre_claim_approved_not_found_blocks_without_auto_retry(tmp_path: Path) -> None:
    firm, _clk, _db = _new_firm(tmp_path, "preclaim_nf")
    item = firm.approvals.enqueue(
        kind="order", title="Buy ABC", reason="test", order=_schema_order("pc_nf", "k_pc_nf")
    )
    # Crash RIGHT AFTER decide(APPROVED), BEFORE any order_idempotency claim exists
    firm.approvals.decide(item.approval_id, ActorType.OWNER, approve=True, note="approved pre-claim")
    assert firm.control_plane.idempotency.exists("k_pc_nf") is False

    recovered = firm.recover_pending_approvals()
    assert recovered["k_pc_nf"] == "PRE_CLAIM_ABORTED"
    after = firm.approvals.get(item.approval_id)
    assert after is not None
    assert after.status == "BLOCKED"
    assert "pre-claim" in after.decision_note.lower()
    # Must NOT have created a fill or auto-retried
    assert firm.order_gate.get_fills(limit=10) == []


def test_recover_pre_claim_approved_filled_and_working(tmp_path: Path) -> None:
    firm, _clk, _db = _new_firm(tmp_path, "preclaim_fw")
    # Case A: broker actually filled it (no claim row persisted)
    req_f = _schema_order("pc_fill", "k_pc_fill")
    a_fill = firm.approvals.enqueue(kind="order", title="Buy ABC", reason="test", order=req_f)
    firm.approvals.decide(a_fill.approval_id, ActorType.OWNER, approve=True, note="ok")
    firm.order_gate._broker.place_order(to_domain_order(req_f))

    # Case B: broker reports WORKING (no claim row persisted)
    req_w = _schema_order("pc_work", "k_pc_work")
    a_work = firm.approvals.enqueue(kind="order", title="Buy ABC", reason="test", order=req_w)
    firm.approvals.decide(a_work.approval_id, ActorType.OWNER, approve=True, note="ok")
    orig_lookup = firm.order_gate._broker.get_order_status

    def _lookup(oid: str) -> BrokerOrderLookupResult:
        if oid == "pc_work":
            return BrokerOrderLookupResult(oid, BrokerOrderStatus.WORKING, reason="open")
        return orig_lookup(oid)

    firm.order_gate._broker.get_order_status = _lookup  # type: ignore[method-assign]

    recovered = firm.recover_pending_approvals()
    assert recovered["k_pc_fill"] == "EXECUTED"
    assert recovered["k_pc_work"] == "UNKNOWN_EXECUTION"

    after_f = firm.approvals.get(a_fill.approval_id)
    after_w = firm.approvals.get(a_work.approval_id)
    assert after_f is not None and after_f.status == "EXECUTED" and after_f.fill is not None
    assert after_w is not None and after_w.status == "UNKNOWN_EXECUTION"


def test_crash_boundaries_claimed_in_flight_and_post_mark_executed(tmp_path: Path) -> None:
    firm, clk, db = _new_firm(tmp_path, "boundaries")
    idem = SqliteIdempotencyStore(db)
    now = clk.now_utc()

    # Boundary 2: CLAIMED before IN_FLIGHT, broker never received order -> stays UNKNOWN_EXECUTION (conservative!)
    r_cl = _schema_order("b_claimed", "k_b_claimed")
    a_cl = firm.approvals.enqueue(kind="order", title="Buy ABC", reason="t", order=r_cl)
    firm.approvals.decide(a_cl.approval_id, ActorType.OWNER, approve=True)
    idem.claim_and_consume(idempotency_key="k_b_claimed", order_id="b_claimed", approval_id=a_cl.approval_id, order_digest="d1", now=now)

    # Boundary 3: IN_FLIGHT before broker fill, broker rejects
    r_rj = _schema_order("b_rej", "k_b_rej")
    a_rj = firm.approvals.enqueue(kind="order", title="Buy ABC", reason="t", order=r_rj)
    firm.approvals.decide(a_rj.approval_id, ActorType.OWNER, approve=True)
    firm.approvals.mark_execution_outcome(a_rj.approval_id, status="IN_FLIGHT")
    idem.claim_and_consume(idempotency_key="k_b_rej", order_id="b_rej", approval_id=a_rj.approval_id, order_digest="d2", now=now)
    idem.mark_in_flight("k_b_rej", now)

    # Boundary 4: broker executed & mark_executed ran, crash BEFORE approval updated to EXECUTED
    r_ex = _schema_order("b_exec", "k_b_exec")
    a_ex = firm.approvals.enqueue(kind="order", title="Buy ABC", reason="t", order=r_ex)
    firm.approvals.decide(a_ex.approval_id, ActorType.OWNER, approve=True)
    firm.approvals.mark_execution_outcome(a_ex.approval_id, status="IN_FLIGHT")
    idem.claim_and_consume(idempotency_key="k_b_exec", order_id="b_exec", approval_id=a_ex.approval_id, order_digest="d3", now=now)
    idem.mark_in_flight("k_b_exec", now)
    fill = firm.order_gate._broker.place_order(to_domain_order(r_ex))
    idem.mark_executed("k_b_exec", fill.fill_id, now)

    orig_lookup = firm.order_gate._broker.get_order_status

    def _lookup(oid: str) -> BrokerOrderLookupResult:
        if oid == "b_rej":
            return BrokerOrderLookupResult(oid, BrokerOrderStatus.REJECTED, reason="rms_reject")
        return orig_lookup(oid)

    firm.order_gate._broker.get_order_status = _lookup  # type: ignore[method-assign]

    recovered = firm.recover_pending_approvals()
    assert recovered["k_b_claimed"] == "UNKNOWN_EXECUTION"
    assert recovered["k_b_rej"] == "CONFIRMED_REJECTED"
    assert recovered["k_b_exec"] == "EXECUTED"

    item_cl = firm.approvals.get(a_cl.approval_id)
    item_rj = firm.approvals.get(a_rj.approval_id)
    item_ex = firm.approvals.get(a_ex.approval_id)
    assert item_cl is not None and item_cl.status == "UNKNOWN_EXECUTION"
    assert item_rj is not None and item_rj.status == "BLOCKED"
    assert item_ex is not None and item_ex.status == "EXECUTED" and item_ex.fill is not None


# ---- Safeguard 2: Owner override vs broker-verified truth ----


def test_owner_override_requires_evidence_and_preserves_distinction_from_broker_truth(tmp_path: Path) -> None:
    cfg = load_config(PROJECT_ROOT)
    db = tmp_path / "ovr.db"
    cfg.firm.db_path = str(db)
    cfg.firm.kill_switch_file = str(tmp_path / "ovr.ks")
    cfg.firm.audit_anchor_file = str(tmp_path / "ovr.anc")
    cfg.firm.allow_dev_self_sign = True
    clk = FixedClock(T0)
    cp = build_control_plane(cfg, clock=clk, known_symbols=frozenset({"ABC"}))
    cp.owner_handle.kill_switch_reset.reset(cp.owner_handle.actor, note="init")
    cp.reconciliation.set_expected_positions({})
    cp.order_gate.reconcile()

    idem = SqliteIdempotencyStore(db)
    o = OrderRequest("ord_ovr", "k_ovr", "ABC", OrderSide.BUY, 1, Decimal("100"), Decimal("100"), T0)
    idem.try_claim("k_ovr", "ord_ovr", T0)
    idem.mark_in_flight("k_ovr", T0)
    idem.mark_unknown("k_ovr")

    # mark_confirmed_not_submitted MUST refuse UNKNOWN_EXECUTION (reserved for pre-submit CLAIMED only)
    with pytest.raises(ValueError, match="CLAIMED"):
        idem.mark_confirmed_not_submitted("k_ovr", "fake broker absence", T0)

    # Missing evidence_ref is rejected
    with pytest.raises(ValueError, match="evidence_ref"):
        cp.order_gate.owner_resolve_unknown(
            cp.owner_handle.actor,
            "k_ovr",
            confirm_not_filled=True,
            note="Checked portal manually",
            evidence_ref="   ",
        )

    evidence_payload = '{"portal_ticket":"INC-42","orders_found":0}'
    expected_hash = hashlib.sha256(evidence_payload.encode("utf-8")).hexdigest()
    returned_hash = cp.order_gate.owner_resolve_unknown(
        cp.owner_handle.actor,
        "k_ovr",
        confirm_not_filled=True,
        note="Manual portal check after timeout",
        evidence_ref="ticket:INC-42",
        evidence_payload=evidence_payload,
    )
    assert returned_hash == expected_hash

    rec = idem.get_record("k_ovr")
    assert rec is not None
    assert rec["status"] == "OWNER_OVERRIDDEN_NOT_FILLED"
    assert rec["resolution_kind"] == "OWNER_OVERRIDE"
    # MUST NOT falsify broker_status as NOT_FOUND
    assert rec["broker_status"] != "NOT_FOUND"
    assert rec["evidence_ref"] == "ticket:INC-42"
    assert rec["evidence_hash"] == expected_hash
    assert rec["resolved_by"] == cp.owner_handle.actor.identity.actor_id
    assert rec["resolved_at"] == T0.isoformat()

    # Original idempotency key remains permanently blocked (never auto-retried)
    assert idem.exists("k_ovr") is True
    with pytest.raises(OrderRejectedError):
        cp.order_gate.execute(_sign(cp, clk, o, "apr_ovr_retry"), latest_prices={"ABC": Decimal("100")})

    # Re-submission requires a brand-new order_id, idempotency_key, and fresh owner approval
    o_fresh = OrderRequest("ord_ovr_2", "k_ovr_2", "ABC", OrderSide.BUY, 1, Decimal("100"), Decimal("100"), T0)
    fill = cp.order_gate.execute(_sign(cp, clk, o_fresh, "apr_ovr_2"), latest_prices={"ABC": Decimal("100")})
    assert fill.order_id == "ord_ovr_2"

    # Audit log explicitly records OWNER_OVERRIDE and broker_verified=False
    events = cp.audit_log.list_events(limit=20)
    override_ev = [e for e in events if e.event_type == "owner_overrode_unknown_order"]
    assert len(override_ev) == 1
    assert override_ev[0].payload["resolution_kind"] == "OWNER_OVERRIDE"
    assert override_ev[0].payload["broker_verified"] is False
    assert override_ev[0].payload["evidence_ref"] == "ticket:INC-42"
    assert override_ev[0].payload["evidence_hash"] == expected_hash


# ---- Safeguard 4: Duplicate historical order_id migration & multi-process concurrency ----


def test_paper_broker_migration_fails_closed_with_actionable_error_on_duplicates(tmp_path: Path) -> None:
    db = tmp_path / "legacy_dups.db"
    # Create legacy table without UNIQUE index containing duplicate order_id rows
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            """
            CREATE TABLE dec_paper_fills (
                fill_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                requested_price TEXT NOT NULL,
                fill_price TEXT NOT NULL,
                notional_inr TEXT NOT NULL,
                total_charges_inr TEXT NOT NULL,
                slippage_bps TEXT NOT NULL,
                filled_at TEXT NOT NULL
            )
            """
        )
        for fid, oid in (("f1", "dup_ord_1"), ("f2", "dup_ord_1"), ("f3", "dup_ord_2"), ("f4", "dup_ord_2"), ("f5", "dup_ord_2")):
            conn.execute(
                "INSERT INTO dec_paper_fills VALUES (?, ?, 'ABC', 'BUY', 1, '100', '100', '100', '0', '0', ?)",
                (fid, oid, T0.isoformat()),
            )

    cfg = load_config(PROJECT_ROOT)
    with pytest.raises(RuntimeError, match="dup_ord_1") as exc_info:
        DecimalPaperBroker(
            db_path=db,
            initial_capital_inr=Decimal("100000"),
            cost_schedules=cfg.to_domain_cost_schedules(),
            clock=FixedClock(T0),
        )
    msg = str(exc_info.value)
    assert "dup_ord_1 (count=2)" in msg
    assert "dup_ord_2 (count=3)" in msg
    assert "Remediation" in msg


def test_multiprocess_claim_and_consume_exactly_one_winner(tmp_path: Path) -> None:
    db = tmp_path / "mp_idem.db"
    SqliteIdempotencyStore(db)  # ensure schema initialized before processes race
    ctx = multiprocessing.get_context("spawn")

    # Race 1: same idempotency_key AND same approval_id across 6 OS processes
    barrier = ctx.Barrier(6)
    queue = ctx.Queue()
    procs = [
        ctx.Process(
            target=_mp_claim_worker,
            args=(str(db), barrier, "mp_key_shared", f"ord_{i}", "mp_apr_shared", queue),
        )
        for i in range(6)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=20)
        assert p.exitcode == 0

    results = [queue.get(timeout=5) for _ in range(6)]
    assert sum(1 for ok, _ in results if ok) == 1
    assert sum(1 for ok, _ in results if not ok) == 5

    # Race 2: distinct idempotency_keys competing for the SAME approval_id across 6 OS processes
    barrier2 = ctx.Barrier(6)
    queue2 = ctx.Queue()
    procs2 = [
        ctx.Process(
            target=_mp_claim_worker,
            args=(str(db), barrier2, f"mp_key_diff_{i}", f"ord_d_{i}", "mp_apr_unique", queue2),
        )
        for i in range(6)
    ]
    for p in procs2:
        p.start()
    for p in procs2:
        p.join(timeout=20)
        assert p.exitcode == 0

    results2 = [queue2.get(timeout=5) for _ in range(6)]
    assert sum(1 for ok, _ in results2 if ok) == 1
    assert all(r == "approval_already_used" for ok, r in results2 if not ok)
