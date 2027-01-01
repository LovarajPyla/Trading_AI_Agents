"""Slice 2 (F2) tests: single control plane, Ed25519 owner-side signing, atomic claims & broker lookup."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from trading_firm.adapters.broker_paper_decimal import DecimalPaperBroker
from trading_firm.adapters.clock import FixedClock
from trading_firm.adapters.idempotency_sqlite import SqliteIdempotencyStore
from trading_firm.adapters.signing_ed25519 import Ed25519OwnerSigner, Ed25519SignatureVerifier
from trading_firm.agents.firm import TradingFirm
from trading_firm.bootstrap import LiveModeGuardError, enforce_mode_safety
from trading_firm.config import load_config
from trading_firm.domain.auth import ApprovalVerifier
from trading_firm.domain.order_gate import OrderRejectedError
from trading_firm.domain.types import OrderRequest, OrderSide

PROJECT_ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 6, 15, 5, 0, tzinfo=UTC)


def _sample_order(key: str = "s2_k1") -> OrderRequest:
    return OrderRequest(
        order_id=f"ord_{key}",
        idempotency_key=key,
        symbol="RELIANCE",
        side=OrderSide.BUY,
        quantity=5,
        limit_price=Decimal("2000.00"),
        last_price=Decimal("2000.00"),
        reference_close=Decimal("2000.00"),
        stop_loss_price=Decimal("1900.00"),
        data_timestamp=T0,
    )


def test_trading_firm_uses_hardened_plane_and_has_no_test_broker_attr(firm: TradingFirm) -> None:
    assert not hasattr(firm, "_paper_broker_for_tests")
    assert not hasattr(firm.kill_switch, "reset")
    assert not hasattr(firm.ceo, "reset_kill_switch")
    assert not hasattr(firm.dept_runner, "order_gate")
    # OrderGate holds ONLY public-key verifier (never a private signing key)
    assert isinstance(firm.order_gate._approval_signer, ApprovalVerifier)


def test_ed25519_verification_rejects_wrong_key_tampering_mode_account_and_window() -> None:
    owner_signer = Ed25519OwnerSigner.generate()
    wrong_signer = Ed25519OwnerSigner.generate()
    verifier = ApprovalVerifier(
        Ed25519SignatureVerifier.from_base64(owner_signer.public_key_base64()),
        expected_mode="paper",
        expected_account="acct_1",
    )
    order = _sample_order()
    valid = owner_signer.sign_approval(
        approval_id="apr_ed_1",
        order=order,
        owner_id="owner_1",
        approved_at=T0,
        valid_from=T0 + timedelta(seconds=10),
        expires_at=T0 + timedelta(minutes=10),
        mode="paper",
        account="acct_1",
    )
    # Not yet valid (now < valid_from)
    ok, msg = verifier.verify(valid, T0 + timedelta(seconds=5))
    assert ok is False and "not yet valid" in msg.lower()

    # Valid inside window
    ok, msg = verifier.verify(valid, T0 + timedelta(seconds=30))
    assert ok is True and msg == ""

    # Expired
    ok, msg = verifier.verify(valid, T0 + timedelta(minutes=11))
    assert ok is False and "expired" in msg.lower()

    # Wrong mode
    wrong_mode = owner_signer.sign_approval(
        approval_id="apr_ed_2",
        order=order,
        owner_id="owner_1",
        approved_at=T0,
        expires_at=T0 + timedelta(minutes=10),
        mode="live",
        account="acct_1",
    )
    ok, msg = verifier.verify(wrong_mode, T0 + timedelta(seconds=30))
    assert ok is False and "mode" in msg.lower()

    # Wrong account
    wrong_acct = owner_signer.sign_approval(
        approval_id="apr_ed_3",
        order=order,
        owner_id="owner_1",
        approved_at=T0,
        expires_at=T0 + timedelta(minutes=10),
        mode="paper",
        account="other_acct",
    )
    ok, msg = verifier.verify(wrong_acct, T0 + timedelta(seconds=30))
    assert ok is False and "account" in msg.lower()

    # Signed with wrong Ed25519 private key
    forged = wrong_signer.sign_approval(
        approval_id="apr_ed_4",
        order=order,
        owner_id="owner_1",
        approved_at=T0,
        expires_at=T0 + timedelta(minutes=10),
        mode="paper",
        account="acct_1",
    )
    ok, _ = verifier.verify(forged, T0 + timedelta(seconds=30))
    assert ok is False

    # Tampered order quantity after signing
    tampered = replace(valid, order=replace(order, quantity=99))
    ok, msg = verifier.verify(tampered, T0 + timedelta(seconds=30))
    assert ok is False and "digest" in msg.lower()


def test_external_public_key_mode_refuses_unsigned_approval(tmp_path: Path) -> None:
    from tests.fixtures.synthetic_market_data import seed_fixture_store

    owner = Ed25519OwnerSigner.generate()
    cfg = load_config(PROJECT_ROOT)
    cfg.firm.db_path = str(tmp_path / "firm.db")
    cfg.firm.kill_switch_file = str(tmp_path / "ks.state")
    cfg.firm.audit_anchor_file = str(tmp_path / "anchor.jsonl")
    seed_fixture_store(cfg.firm.db_path)
    firm = TradingFirm(
        cfg,
        owner_public_key_b64=owner.public_key_base64(),
        clock=FixedClock(datetime(2026, 6, 12, 10, 15, tzinfo=UTC)),
        enforce_non_synthetic=False,
    )
    # Server holds NO private key!
    assert firm._owner_handle.approval_signer is None

    cycle = firm.run_cycle()
    first = cycle.proposed_approvals[0]
    with pytest.raises(PermissionError, match="Ed25519"):
        firm.owner_decide_approval(first.approval_id, approve=True)


def test_atomic_claim_and_consume_rolls_back_on_conflict(tmp_path: Path) -> None:
    store = SqliteIdempotencyStore(tmp_path / "idem.db")
    # First claim+consume succeeds atomically
    ok, err = store.claim_and_consume(
        idempotency_key="k_1",
        order_id="o_1",
        approval_id="a_1",
        order_digest="d_1",
        now=T0,
    )
    assert ok is True and err == ""

    # Reusing approval_id with a NEW idempotency_key MUST fail AND roll back k_2!
    ok2, err2 = store.claim_and_consume(
        idempotency_key="k_2",
        order_id="o_2",
        approval_id="a_1",
        order_digest="d_2",
        now=T0,
    )
    assert ok2 is False and err2 == "approval_already_used"
    assert store.exists("k_2") is False, "k_2 must be rolled back when approval_id conflicts"

    # Reusing idempotency_key with a NEW approval_id MUST fail AND roll back a_2!
    ok3, err3 = store.claim_and_consume(
        idempotency_key="k_1",
        order_id="o_3",
        approval_id="a_2",
        order_digest="d_3",
        now=T0,
    )
    assert ok3 is False and err3 == "duplicate_idempotency_key"


def test_unresolved_unknown_orders_resolved_by_broker_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.fixtures.synthetic_market_data import seed_fixture_store

    cfg = load_config(PROJECT_ROOT)
    cfg.firm.db_path = str(tmp_path / "res.db")
    cfg.firm.kill_switch_file = str(tmp_path / "ks.state")
    cfg.firm.audit_anchor_file = str(tmp_path / "anchor.jsonl")
    cfg.firm.allow_dev_self_sign = True
    seed_fixture_store(cfg.firm.db_path)
    firm = TradingFirm(cfg, enforce_non_synthetic=False)
    store = firm.control_plane.idempotency

    # Simulate an executed order whose idempotency row stayed UNKNOWN after a crash
    order = _sample_order("crash_k1")
    assert firm.control_plane.owner_handle.approval_signer is not None
    now = firm.control_plane.clock.now_utc()
    approved = firm.control_plane.owner_handle.approval_signer.sign_approval(
        approval_id="apr_crash_1",
        order=replace(order, data_timestamp=now),
        owner_id="owner_primary",
        approved_at=now,
        expires_at=now + timedelta(minutes=15),
        mode=firm.control_plane.mode,
        account=firm.control_plane.account_id,
    )
    fill = firm.order_gate.execute(approved)
    assert fill.order_id == order.order_id

    # Create a second UNKNOWN_EXECUTION key: must NEVER be auto-released without owner auth (F5)
    store.try_claim("ghost_k2", "ord_ghost_2", now)
    store.mark_unknown("ghost_k2")
    unresolved = store.list_unresolved()
    assert any(k == "ghost_k2" and st == "UNKNOWN_EXECUTION" for k, _, st in unresolved)

    outcomes = dict(firm.order_gate.resolve_unresolved_orders())
    assert outcomes["ghost_k2"] == "UNKNOWN_EXECUTION"
    assert store.exists("ghost_k2") is True

    # Explicit owner-authorized override records evidence while retaining audit trail & block
    firm.order_gate.owner_resolve_unknown(
        firm.control_plane.owner_handle.actor,
        "ghost_k2",
        confirm_not_filled=True,
        note="Verified absent in broker portal",
        evidence_ref="portal:ticket-101",
        evidence_payload='{"ticket":"101","status":"no_order_found"}',
    )
    assert store.exists("ghost_k2") is True
    assert store.list_unresolved() == []

    # And ensure live mode refuses startup without TRADING_FIRM_OWNER_PUBLIC_KEY
    monkeypatch.setenv("TRADING_FIRM_LIVE_CONFIRM", "I_ACCEPT_REAL_RISK")
    monkeypatch.delenv("TRADING_FIRM_OWNER_PUBLIC_KEY", raising=False)
    live_cfg = load_config(PROJECT_ROOT)
    live_cfg.firm.mode = "live"
    live_cfg.firm.live_acknowledged = True
    live_cfg.risk_limits.enforce_market_hours = True
    live_cfg.risk_limits.require_owner_approval = True
    with pytest.raises(LiveModeGuardError, match="TRADING_FIRM_OWNER_PUBLIC_KEY"):
        enforce_mode_safety(live_cfg)

    # Also exercise DecimalPaperBroker + FixedClock directly without private leak
    broker = DecimalPaperBroker(
        db_path=tmp_path / "br.db",
        initial_capital_inr=Decimal("100000"),
        cost_schedules=cfg.to_domain_cost_schedules(),
        clock=FixedClock(T0),
    )
    assert broker.get_fills(limit=10) == []


def test_order_gate_marks_unknown_on_broker_error(firm: TradingFirm) -> None:
    def _boom(_order: object) -> None:
        raise RuntimeError("broker timeout")

    firm.order_gate._broker.place_order = _boom  # type: ignore[method-assign]
    now = firm.control_plane.clock.now_utc()
    assert firm.control_plane.owner_handle.approval_signer is not None
    approved = firm.control_plane.owner_handle.approval_signer.sign_approval(
        approval_id="apr_err_1",
        order=replace(_sample_order("err_k1"), data_timestamp=now),
        owner_id="owner_primary",
        approved_at=now,
        expires_at=now + timedelta(minutes=15),
        mode=firm.control_plane.mode,
        account=firm.control_plane.account_id,
    )
    with pytest.raises(RuntimeError, match="broker timeout"):
        firm.order_gate.execute(approved)
    # Key stays UNKNOWN_EXECUTION (NEVER silently released / auto-retried!)
    unresolved = dict((k, st) for k, _, st in firm.control_plane.idempotency.list_unresolved())
    assert unresolved["err_k1"] == "UNKNOWN_EXECUTION"
    with pytest.raises(OrderRejectedError):
        firm.order_gate.execute(approved)
