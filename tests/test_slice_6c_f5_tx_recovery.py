"""Slice 6c TDD regression tests for F5 (durable approval transaction recovery & UNKNOWN_EXECUTION)."""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from trading_firm.adapters.broker_paper_decimal import DecimalPaperBroker
from trading_firm.adapters.clock import FixedClock
from trading_firm.adapters.idempotency_sqlite import SqliteIdempotencyStore
from trading_firm.agents.control_view import to_domain_order
from trading_firm.agents.firm import TradingFirm
from trading_firm.bootstrap import build_control_plane
from trading_firm.config import load_config
from trading_firm.domain.order_gate import OrderRejectedError
from trading_firm.domain.types import (
    ActorRole,
    BrokerOrderLookupResult,
    BrokerOrderStatus,
    OrderRequest,
    OrderSide,
    PermissionAction,
)
from trading_firm.models.schemas import ActorType
from trading_firm.models.schemas import OrderRequest as SchemaOrderRequest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)


def _new_cp(tmp_path: Path, name: str = "r") -> tuple[Any, FixedClock, Path]:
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


def test_f5_resolve_recovers_filled_order_beyond_500_fills(tmp_path: Path) -> None:
    cp, clk, _ = _new_cp(tmp_path, "over500")
    o1 = OrderRequest(
        order_id="old_filled", idempotency_key="k_old", symbol="ABC",
        side=OrderSide.BUY, quantity=1, limit_price=Decimal("100"),
        last_price=Decimal("100"), data_timestamp=T0,
    )
    cp.idempotency.try_claim("k_old", "old_filled", T0)
    cp.idempotency.mark_in_flight("k_old", clk.now_utc())
    cp.order_gate._broker.place_order(o1)
    for i in range(505):
        clk.advance(seconds=1)
        cp.order_gate._broker.place_order(
            OrderRequest(
                order_id=f"new_{i}", idempotency_key=f"kn_{i}", symbol="ABC",
                side=OrderSide.BUY, quantity=1, limit_price=Decimal("100"),
                last_price=Decimal("100"), data_timestamp=clk.now_utc(),
            )
        )
    outcomes = dict(cp.order_gate.resolve_unresolved_orders())
    assert outcomes["k_old"] == "EXECUTED"
    assert cp.idempotency.exists("k_old") is True
    assert cp.idempotency.list_unresolved() == []


def test_f5_unknown_execution_never_auto_released_and_requires_owner_auth(tmp_path: Path) -> None:
    cp, clk, _ = _new_cp(tmp_path, "unk")
    broker = cp.order_gate._broker
    o = OrderRequest(
        order_id="ord_unk", idempotency_key="k_unk", symbol="ABC",
        side=OrderSide.BUY, quantity=1, limit_price=Decimal("100"),
        last_price=Decimal("100"), data_timestamp=T0,
    )
    approved = _sign(cp, clk, o, "apr_unk")

    orig_place = broker.place_order

    def _boom(_order: OrderRequest) -> Any:
        raise TimeoutError("broker connection dropped mid-submit")

    broker.place_order = _boom  # type: ignore[method-assign]
    with pytest.raises(TimeoutError):
        cp.order_gate.execute(approved, latest_prices={"ABC": Decimal("100")})

    # Must be durably recorded as UNKNOWN_EXECUTION (NOT deleted, NOT retryable!)
    unresolved = dict((k, st) for k, _, st in cp.idempotency.list_unresolved())
    assert unresolved["k_unk"] == "UNKNOWN_EXECUTION"

    broker.place_order = orig_place  # type: ignore[method-assign]
    with pytest.raises(OrderRejectedError):
        cp.order_gate.execute(approved, latest_prices={"ABC": Decimal("100")})

    # Even when broker lookup returns WORKING, UNAVAILABLE, NOT_FOUND, or raises -> STAY UNKNOWN_EXECUTION!
    for reply in (
        BrokerOrderLookupResult("ord_unk", BrokerOrderStatus.WORKING, reason="pending"),
        BrokerOrderLookupResult("ord_unk", BrokerOrderStatus.UNAVAILABLE, reason="timeout"),
        BrokerOrderLookupResult("ord_unk", BrokerOrderStatus.NOT_FOUND, reason="absent_after_inflight"),
    ):
        broker.get_order_status = lambda _oid, _r=reply: _r  # type: ignore[method-assign]
        res = dict(cp.order_gate.resolve_unresolved_orders())
        assert res["k_unk"] == "UNKNOWN_EXECUTION"
        assert cp.idempotency.exists("k_unk") is True

    def _lookup_err(_oid: str) -> BrokerOrderLookupResult:
        raise ConnectionError("broker lookup down")

    broker.get_order_status = _lookup_err  # type: ignore[method-assign]
    assert dict(cp.order_gate.resolve_unresolved_orders())["k_unk"] == "UNKNOWN_EXECUTION"

    # Non-owner CANNOT authorize overriding UNKNOWN_EXECUTION
    agent_actor = cp.token_service.issue(
        actor_id="agent1",
        role=ActorRole.EXECUTION_DEPT,
        issued_at=T0,
        ttl=timedelta(hours=1),
        scopes=frozenset({PermissionAction.PROPOSE_ORDERS}),
        nonce="n_agent_unk",
    )
    with pytest.raises(PermissionError):
        cp.order_gate.owner_resolve_unknown(
            agent_actor,
            "k_unk",
            confirm_not_filled=True,
            note="nope",
            evidence_ref="ticket:bad",
            evidence_payload='{"ticket":"bad"}',
        )

    # Authenticated Owner can explicitly override with evidence_ref + evidence_payload (distinct from broker truth; row retained!)
    cp.order_gate.owner_resolve_unknown(
        cp.owner_handle.actor,
        "k_unk",
        confirm_not_filled=True,
        note="Confirmed absent in broker portal",
        evidence_ref="portal:INC-6C",
        evidence_payload='{"ticket":"INC-6C","orders":[]}',
    )
    assert cp.idempotency.list_unresolved() == []
    assert cp.idempotency.exists("k_unk") is True
    rec = cp.idempotency.get_record("k_unk")
    assert rec is not None and rec["status"] == "OWNER_OVERRIDDEN_NOT_FILLED"
    assert rec["resolution_kind"] == "OWNER_OVERRIDE"


def test_f5_paper_broker_unique_order_id_refuses_double_fill(tmp_path: Path) -> None:
    cfg = load_config(PROJECT_ROOT)
    clk = FixedClock(T0)
    broker = DecimalPaperBroker(
        db_path=tmp_path / "uniq.db",
        initial_capital_inr=Decimal("100000"),
        cost_schedules=cfg.to_domain_cost_schedules(),
        clock=clk,
    )
    o = OrderRequest(
        order_id="dup_oid", idempotency_key="k1", symbol="ABC",
        side=OrderSide.BUY, quantity=1, limit_price=Decimal("100"),
        last_price=Decimal("100"), data_timestamp=T0,
    )
    broker.place_order(o)
    with pytest.raises(sqlite3.IntegrityError):
        broker.place_order(o)


def test_f5_concurrent_execute_submits_exactly_once(tmp_path: Path) -> None:
    cp, clk, _ = _new_cp(tmp_path, "conc")
    o = OrderRequest(
        order_id="race_oid", idempotency_key="k_race", symbol="ABC",
        side=OrderSide.BUY, quantity=1, limit_price=Decimal("100"),
        last_price=Decimal("100"), data_timestamp=T0,
    )
    approved = _sign(cp, clk, o, "apr_race")
    successes: list[str] = []
    rejections: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def _worker() -> None:
        barrier.wait()
        try:
            f = cp.order_gate.execute(approved, latest_prices={"ABC": Decimal("100")})
            with lock:
                successes.append(f.fill_id)
        except OrderRejectedError:
            with lock:
                rejections.append("rejected")

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(successes) == 1
    assert len(rejections) == 7
    assert len(cp.order_gate.get_fills(limit=50)) == 1


def test_f5_crash_injection_recovery_across_approval_queue_and_broker(tmp_path: Path) -> None:
    cfg = load_config(PROJECT_ROOT)
    db = tmp_path / "firm_crash.db"
    cfg.firm.db_path = str(db)
    cfg.firm.kill_switch_file = str(tmp_path / "firm_crash.ks")
    cfg.firm.audit_anchor_file = str(tmp_path / "firm_crash.anc")
    cfg.firm.allow_dev_self_sign = True
    clk = FixedClock(T0)
    firm = TradingFirm(cfg, clock=clk)
    firm.owner_reset_kill_switch("init")

    # Put a real price row for ABC so exact Decimal pricing works
    from trading_firm.domain.market_data import DataProvenance, OhlcvBar, compute_bars_hash

    b = [OhlcvBar(T0.date(), "ABC", Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), 1000, "INEABC")]
    firm.data_store.load_ohlcv_bars(
        b, DataProvenance("nse_udiff_bhavcopy", "https://x", T0, "raw", "lic", compute_bars_hash(b), True, False)
    )
    firm.order_gate._known_symbols = frozenset({"ABC"})

    req = SchemaOrderRequest(
        order_id="crash_oid",
        idempotency_key="k_crash",
        symbol="ABC",
        side=OrderSide.BUY,
        quantity=1,
        limit_price=100.0,
        last_price=100.0,
        data_timestamp=T0,
        reason="crash recovery test",
    )
    item = firm.approvals.enqueue(kind="order", title="Buy ABC", reason="test", order=req)

    # Simulate crash AFTER broker fill succeeded AND approval marked IN_FLIGHT, BEFORE mark_executed & EXECUTED!
    firm.approvals.decide(item.approval_id, ActorType.OWNER, approve=True, note="approved")
    firm.approvals.mark_execution_outcome(item.approval_id, status="IN_FLIGHT")
    idem = SqliteIdempotencyStore(db)
    idem.claim_and_consume(
        idempotency_key="k_crash",
        order_id="crash_oid",
        approval_id=item.approval_id,
        order_digest="d1",
        now=T0,
    )
    idem.mark_in_flight("k_crash", T0)
    firm.order_gate._broker.place_order(to_domain_order(req))

    # Recovery MUST synchronize idempotency -> EXECUTED and approval -> EXECUTED with fill!
    recovered = firm.recover_pending_approvals()
    assert recovered["k_crash"] == "EXECUTED"
    after = firm.approvals.get(item.approval_id)
    assert after is not None
    assert after.status == "EXECUTED"
    assert after.fill is not None and after.fill.order_id == "crash_oid"


def test_f5_close_all_positions_marks_unknown_on_broker_error(tmp_path: Path) -> None:
    cp, clk, _ = _new_cp(tmp_path, "closeall_err")
    o = OrderRequest(
        order_id="seed_buy", idempotency_key="k_seed", symbol="ABC",
        side=OrderSide.BUY, quantity=2, limit_price=Decimal("100"),
        last_price=Decimal("100"), data_timestamp=T0,
    )
    cp.order_gate.execute(_sign(cp, clk, o, "apr_seed"), latest_prices={"ABC": Decimal("100")})

    def _boom(_order: OrderRequest) -> Any:
        raise TimeoutError("close all dropped")

    cp.order_gate._broker.place_order = _boom  # type: ignore[method-assign]
    with pytest.raises(TimeoutError, match="close all dropped"):
        cp.order_gate.close_all_positions(
            cp.owner_handle.actor, "CONFIRM CLOSE ALL", latest_prices={"ABC": Decimal("100")}
        )
    unresolved = dict((k, st) for k, _, st in cp.idempotency.list_unresolved())
    assert any(st == "UNKNOWN_EXECUTION" for st in unresolved.values())

