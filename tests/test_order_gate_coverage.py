"""Targeted edge-case tests driving OrderGate and risk_checks to 100% coverage."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from trading_firm.adapters.audit_anchor_file import AppendOnlyFileAnchor
from trading_firm.adapters.audit_sqlite import SqliteAuditLog
from trading_firm.adapters.clock import FixedClock
from trading_firm.adapters.idempotency_sqlite import (
    InMemoryIdempotencyStore,
    InMemoryUsedApprovalStore,
)
from trading_firm.adapters.kill_switch_file import FileKillSwitchStore
from trading_firm.adapters.reconciliation import LedgerReconciliationAdapter
from trading_firm.domain.auth import ActorTokenService, ApprovalSigner
from trading_firm.domain.kill_switch import KillSwitchService
from trading_firm.domain.order_gate import OrderGate, OrderRejectedError
from trading_firm.domain.risk_checks import (
    OrderCheckContext,
    check_approved_order,
    check_daily_loss,
    check_kill_switch_disarmed,
    check_no_leverage,
    check_peak_drawdown,
    check_position_cap,
    check_price_band,
    check_price_deviation,
    check_reconciliation,
    check_risk_per_trade,
)
from trading_firm.domain.types import (
    ActorRole,
    Fill,
    KillSwitchState,
    OrderRequest,
    OrderSide,
    PermissionAction,
    PortfolioSnapshot,
    ReconciliationStatus,
    RiskLimits,
)

NOW = datetime(2026, 6, 11, 5, 0, tzinfo=UTC)


class _FlakyBroker:
    """Minimal BrokerPort fake for testing claim-race, failure-release, and error streak branches."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.fills: list[Fill] = []

    def place_order(self, order: OrderRequest) -> Fill:
        if self.fail:
            raise RuntimeError("broker socket down")
        fill = Fill(
            fill_id=f"f_{len(self.fills)+1}",
            order_id=order.order_id,
            symbol=order.symbol,
            side=order.side,
            quantity=order.quantity,
            requested_price=order.limit_price,
            fill_price=order.limit_price,
            notional_inr=order.limit_price * order.quantity,
            total_charges_inr=Decimal("1.00"),
            slippage_bps=Decimal("0"),
            filled_at=NOW,
        )
        self.fills.append(fill)
        return fill

    def cancel_all_open(self) -> int:
        return 0

    def get_snapshot(self, latest_prices: dict[str, Decimal] | None = None) -> PortfolioSnapshot:
        return PortfolioSnapshot(
            as_of=NOW,
            cash_inr=Decimal("1000000"),
            holdings_value_inr=Decimal("0"),
            equity_inr=Decimal("1000000"),
            peak_equity_inr=Decimal("1000000"),
            day_start_equity_inr=Decimal("1000000"),
            daily_pnl_pct=Decimal("0"),
            drawdown_from_peak_pct=Decimal("0"),
            gross_exposure_pct=Decimal("0"),
        )

    def get_fills(self, limit: int = 100) -> list[Fill]:
        return self.fills[:limit]

    def get_order_status(self, order_id: str) -> object:
        from trading_firm.domain.types import BrokerOrderLookupResult, BrokerOrderStatus

        for f in self.fills:
            if f.order_id == order_id:
                return BrokerOrderLookupResult(order_id, BrokerOrderStatus.FILLED, fill=f)
        if getattr(self, "reject_lookup", False):
            return BrokerOrderLookupResult(order_id, BrokerOrderStatus.REJECTED, reason="broker_rejected")
        if getattr(self, "lookup_error", False):
            raise RuntimeError("lookup down")
        return BrokerOrderLookupResult(order_id, BrokerOrderStatus.NOT_FOUND)


class _RejectClaimIdem(InMemoryIdempotencyStore):
    def try_claim(self, key: str, order_id: str, claimed_at: datetime) -> bool:
        return False


class _RejectConsumeApproval(InMemoryUsedApprovalStore):
    def try_consume(self, approval_id: str, order_digest: str, consumed_at: datetime) -> bool:
        return False


def _ctx(
    *,
    limits: RiskLimits | None = None,
    order: OrderRequest | None = None,
    snap: PortfolioSnapshot | None = None,
    ks_armed: bool = False,
    approved_none: bool = False,
    approval_valid: bool = True,
    approval_used: bool = False,
    rec: ReconciliationStatus | None = None,
) -> OrderCheckContext:
    o = order or OrderRequest("o", "i", "TCS", OrderSide.BUY, 1, Decimal("100"), Decimal("100"), NOW)
    s = snap or PortfolioSnapshot(
        NOW, Decimal("100"), Decimal("0"), Decimal("100"),
        Decimal("100"), Decimal("100"), Decimal("0"), Decimal("0"), Decimal("0"),
    )
    return OrderCheckContext(
        order=o,
        approved=None if approved_none else ApprovalSigner(b"k").sign(
            approval_id="a", order=o, owner_id="o", approved_at=NOW, expires_at=NOW + timedelta(hours=1)
        ),
        approval_valid=approval_valid,
        approval_error="bad",
        approval_already_used=approval_used,
        kill_switch_state=KillSwitchState(armed=ks_armed, reason="r" if ks_armed else ""),
        limits=limits or RiskLimits(),
        known_symbols=frozenset({"TCS"}),
        snapshot=s,
        now_utc=NOW,
        is_duplicate_key=False,
        recent_ops_count=0,
        daily_order_count=0,
        reconciliation=rec,
    )


def test_risk_check_remaining_branches() -> None:
    assert check_kill_switch_disarmed(_ctx(ks_armed=True)).passed is False
    # Approval bypass disabled, missing ApprovedOrder, invalid approval
    assert check_approved_order(_ctx(limits=RiskLimits(require_owner_approval=False))).passed is True
    assert check_approved_order(_ctx(approved_none=True)).passed is False
    assert check_approved_order(_ctx(approval_valid=False)).passed is False

    # Non-positive price/ref branches
    bad_px = OrderRequest("o", "i", "TCS", OrderSide.BUY, 1, Decimal("0"), Decimal("0"), NOW, reference_close=Decimal("0"))
    assert check_price_deviation(_ctx(order=bad_px)).passed is False
    assert check_price_band(_ctx(order=bad_px)).passed is False

    # Missing reconciliation & mismatched reconciliation
    assert check_reconciliation(_ctx(rec=None)).passed is False
    assert check_reconciliation(_ctx(rec=ReconciliationStatus(NOW, False, ("TCS: 1 vs 0",)))).passed is False

    # Drawdown breach, daily loss breach, zero equity, insufficient cash (no leverage)
    zero_eq = PortfolioSnapshot(
        NOW, Decimal("0"), Decimal("0"), Decimal("0"),
        Decimal("100"), Decimal("100"), Decimal("-5"), Decimal("12"), Decimal("0"),
    )
    assert check_peak_drawdown(_ctx(snap=zero_eq)).passed is False
    assert check_daily_loss(_ctx(snap=zero_eq)).passed is False
    assert check_position_cap(_ctx(snap=zero_eq)).passed is False
    assert check_no_leverage(_ctx(snap=zero_eq)).passed is False
    assert check_risk_per_trade(_ctx(snap=zero_eq)).passed is False


def test_order_gate_remaining_branches(tmp_path: Path) -> None:
    clk = FixedClock(NOW)
    tokens = ActorTokenService(owner_key=b"ok1", agent_key=b"ak1")
    signer = ApprovalSigner(b"ap1")
    audit = SqliteAuditLog(
        db_path=tmp_path / "a.db", signing_key=b"au1", clock=clk,
        anchor_port=AppendOnlyFileAnchor(tmp_path / "anc.jsonl"),
    )
    ks_store = FileKillSwitchStore(tmp_path / "ks.s")
    ks_store.write(KillSwitchState(armed=False))
    ks = KillSwitchService(store=ks_store, clock=clk, token_service=tokens, audit_log=audit)
    ctrl = tokens.issue(
        actor_id="ctrl", role=ActorRole.CONTROL_LAYER, issued_at=NOW,
        ttl=timedelta(days=7), scopes=frozenset({PermissionAction.TRIGGER_KILL_SWITCH}), nonce="n",
    )
    rec = LedgerReconciliationAdapter(clk)
    rec.reconcile_now({})
    broker = _FlakyBroker(fail=True)

    # 1. Broker failure releases idempotency claim (while approval remains consumed!) and records error
    idem = InMemoryIdempotencyStore()
    gate = OrderGate(
        broker=broker, kill_switch_reader=ks.reader, kill_switch_trigger=ks.triggerer,
        control_actor=ctrl, token_service=tokens, approval_signer=signer,
        used_approvals=InMemoryUsedApprovalStore(), idempotency_store=idem,
        reconciliation=rec, audit_log=audit, clock=clk, limits=RiskLimits(),
        known_symbols=frozenset({"TCS"}),
    )
    ord1 = OrderRequest("o1", "i1", "TCS", OrderSide.BUY, 1, Decimal("100"), Decimal("100"), NOW)
    apr1 = signer.sign(approval_id="a1", order=ord1, owner_id="own", approved_at=NOW, expires_at=NOW + timedelta(hours=1))
    with pytest.raises(RuntimeError, match="broker socket down"):
        gate.execute(apr1)
    # F5 invariant: ambiguous broker error marks key UNKNOWN_EXECUTION (never auto-retried / released!)
    assert idem.exists("i1") is True
    assert idem.list_unresolved() == [("i1", "o1", "UNKNOWN_EXECUTION")]
    # Lookup error keeps UNKNOWN_EXECUTION
    broker.lookup_error = True  # type: ignore[attr-defined]
    assert gate.resolve_unresolved_orders() == [("i1", "UNKNOWN_EXECUTION")]
    broker.lookup_error = False  # type: ignore[attr-defined]
    # When broker lookup reports the fill, resolve_unresolved_orders marks it EXECUTED
    broker.fills.append(Fill("f_lookup", "o1", "TCS", OrderSide.BUY, 1, Decimal("100"), Decimal("100"), Decimal("100"), Decimal("0"), Decimal("0"), NOW))
    assert gate.resolve_unresolved_orders() == [("i1", "EXECUTED")]
    assert idem.list_unresolved() == []
    # Cover REJECTED lookup + owner_resolve_unknown + get_order_status delegation
    idem.try_claim("i_rej", "o_rej", NOW)
    idem.mark_unknown("i_rej")
    broker.reject_lookup = True  # type: ignore[attr-defined]
    assert gate.resolve_unresolved_orders() == [("i_rej", "CONFIRMED_REJECTED")]
    broker.reject_lookup = False  # type: ignore[attr-defined]
    assert gate.get_order_status("o_rej") is not None
    owner_tok = tokens.issue(
        actor_id="own",
        role=ActorRole.OWNER,
        issued_at=NOW,
        ttl=timedelta(hours=1),
        scopes=frozenset({PermissionAction.APPROVE_ORDERS}),
        nonce="n_own_ow",
    )
    idem.try_claim("i_ow", "o_ow", NOW)
    idem.mark_unknown("i_ow")
    with pytest.raises(ValueError, match="confirm_not_filled"):
        gate.owner_resolve_unknown(
            owner_tok, "i_ow", confirm_not_filled=False, note="ok", evidence_ref="ref-1", evidence_payload='{"ok":true}'
        )
    with pytest.raises(ValueError, match="evidence_ref"):
        gate.owner_resolve_unknown(
            owner_tok, "i_ow", confirm_not_filled=True, note="ok", evidence_ref="", evidence_payload='{"ok":true}'
        )
    with pytest.raises(ValueError, match="evidence_hash"):
        gate.owner_resolve_unknown(
            owner_tok,
            "i_ow",
            confirm_not_filled=True,
            note="Confirmed absent",
            evidence_ref="ticket:ow-1",
            evidence_payload='{"ticket":"ow-1","orders":[]}',
            evidence_hash="0" * 64,
        )
    ev_hash = gate.owner_resolve_unknown(
        owner_tok,
        "i_ow",
        confirm_not_filled=True,
        note="Confirmed absent",
        evidence_ref="ticket:ow-1",
        evidence_payload='{"ticket":"ow-1","orders":[]}',
    )
    assert len(ev_hash) == 64
    assert idem.list_unresolved() == []

    # 2. Fresh order + approval after resolution succeeds + get_fills + day rollover + race claim/consume rejection
    broker.fail = False
    ord1b = OrderRequest("o1b", "i1b", "TCS", OrderSide.BUY, 1, Decimal("100"), Decimal("100"), NOW)
    apr1b = signer.sign(approval_id="a1b", order=ord1b, owner_id="own", approved_at=NOW, expires_at=NOW + timedelta(hours=1))
    gate.execute(apr1b)
    assert len(gate.get_fills()) == 2
    # Cover atomic_claim rejection branch on OrderGate
    class _RejectAtomic:
        def claim_and_consume(self, **_kw: object) -> tuple[bool, str]:
            return False, "conflict"

    gate_atomic_fail = OrderGate(
        broker=broker, kill_switch_reader=ks.reader, kill_switch_trigger=ks.triggerer,
        control_actor=ctrl, token_service=tokens, approval_signer=signer,
        used_approvals=InMemoryUsedApprovalStore(), idempotency_store=InMemoryIdempotencyStore(),
        atomic_claim=_RejectAtomic(),
        reconciliation=rec, audit_log=audit, clock=clk, limits=RiskLimits(),
        known_symbols=frozenset({"TCS"}),
    )
    ord1c = OrderRequest("o1c", "i1c", "TCS", OrderSide.BUY, 1, Decimal("100"), Decimal("100"), NOW)
    apr1c = signer.sign(approval_id="a1c", order=ord1c, owner_id="own", approved_at=NOW, expires_at=NOW + timedelta(hours=1))
    with pytest.raises(OrderRejectedError):
        gate_atomic_fail.execute(apr1c)
    clk.advance(86500)
    gate.reconcile()

    gate_dup_race = OrderGate(
        broker=broker, kill_switch_reader=ks.reader, kill_switch_trigger=ks.triggerer,
        control_actor=ctrl, token_service=tokens, approval_signer=signer,
        used_approvals=InMemoryUsedApprovalStore(), idempotency_store=_RejectClaimIdem(),
        reconciliation=rec, audit_log=audit, clock=clk, limits=RiskLimits(),
        known_symbols=frozenset({"TCS"}),
    )
    ord2 = OrderRequest("o2", "i2", "TCS", OrderSide.BUY, 1, Decimal("100"), Decimal("100"), clk.now_utc())
    apr2 = signer.sign(approval_id="a2", order=ord2, owner_id="own", approved_at=clk.now_utc(), expires_at=clk.now_utc() + timedelta(hours=1))
    with pytest.raises(OrderRejectedError):
        gate_dup_race.execute(apr2)

    idem3 = InMemoryIdempotencyStore()
    gate_apr_race = OrderGate(
        broker=broker, kill_switch_reader=ks.reader, kill_switch_trigger=ks.triggerer,
        control_actor=ctrl, token_service=tokens, approval_signer=signer,
        used_approvals=_RejectConsumeApproval(), idempotency_store=idem3,
        reconciliation=rec, audit_log=audit, clock=clk, limits=RiskLimits(),
        known_symbols=frozenset({"TCS"}),
    )
    ord3 = OrderRequest("o3", "i3", "TCS", OrderSide.BUY, 1, Decimal("100"), Decimal("100"), clk.now_utc())
    apr3 = signer.sign(approval_id="a3", order=ord3, owner_id="own", approved_at=clk.now_utc(), expires_at=clk.now_utc() + timedelta(hours=1))
    with pytest.raises(OrderRejectedError):
        gate_apr_race.execute(apr3)
    assert idem3.exists("i3") is False

    # 3. Direct _build_context(approved=None) branch coverage + close_all with empty/zero qty
    ctx_none = gate._build_context(ord3, None, None)
    assert ctx_none.approval_valid is False
    owner = tokens.issue(
        actor_id="own", role=ActorRole.OWNER, issued_at=clk.now_utc(),
        ttl=timedelta(hours=1), scopes=frozenset({PermissionAction.CLOSE_ALL_POSITIONS}), nonce="no",
    )
    assert gate.close_all_positions(owner, "CONFIRM CLOSE ALL") == []
    # Also verify zero-qty positions returned by broker snapshot are skipped
    from trading_firm.domain.types import Position

    class _ZeroPosBroker(_FlakyBroker):
        def get_snapshot(self, latest_prices: dict[str, Decimal] | None = None) -> PortfolioSnapshot:
            base = super().get_snapshot(latest_prices)
            return PortfolioSnapshot(
                as_of=base.as_of, cash_inr=base.cash_inr, holdings_value_inr=base.holdings_value_inr,
                equity_inr=base.equity_inr, peak_equity_inr=base.peak_equity_inr,
                day_start_equity_inr=base.day_start_equity_inr, daily_pnl_pct=base.daily_pnl_pct,
                drawdown_from_peak_pct=base.drawdown_from_peak_pct, gross_exposure_pct=base.gross_exposure_pct,
                positions=(Position("TCS", 0, Decimal("100"), Decimal("100"), Decimal("0"), Decimal("0")),),
            )

    gate_zero = OrderGate(
        broker=_ZeroPosBroker(), kill_switch_reader=ks.reader, kill_switch_trigger=ks.triggerer,
        control_actor=ctrl, token_service=tokens, approval_signer=signer,
        used_approvals=InMemoryUsedApprovalStore(), idempotency_store=InMemoryIdempotencyStore(),
        reconciliation=rec, audit_log=audit, clock=clk, limits=RiskLimits(),
        known_symbols=frozenset({"TCS"}),
    )
    assert gate_zero.close_all_positions(owner, "CONFIRM CLOSE ALL") == []
    # Also cover close_all_positions skipping a duplicate idempotency key (try_claim -> False)
    class _OnePosBroker(_FlakyBroker):
        def get_snapshot(self, latest_prices: dict[str, Decimal] | None = None) -> PortfolioSnapshot:
            base = super().get_snapshot(latest_prices)
            return PortfolioSnapshot(
                as_of=base.as_of, cash_inr=base.cash_inr, holdings_value_inr=base.holdings_value_inr,
                equity_inr=base.equity_inr, peak_equity_inr=base.peak_equity_inr,
                day_start_equity_inr=base.day_start_equity_inr, daily_pnl_pct=base.daily_pnl_pct,
                drawdown_from_peak_pct=base.drawdown_from_peak_pct, gross_exposure_pct=base.gross_exposure_pct,
                positions=(Position("TCS", 2, Decimal("100"), Decimal("100"), Decimal("200"), Decimal("0")),),
            )

    gate_close_dup = OrderGate(
        broker=_OnePosBroker(), kill_switch_reader=ks.reader, kill_switch_trigger=ks.triggerer,
        control_actor=ctrl, token_service=tokens, approval_signer=signer,
        used_approvals=InMemoryUsedApprovalStore(), idempotency_store=_RejectClaimIdem(),
        reconciliation=rec, audit_log=audit, clock=clk, limits=RiskLimits(),
        known_symbols=frozenset({"TCS"}),
    )
    assert gate_close_dup.close_all_positions(owner, "CONFIRM CLOSE ALL") == []
