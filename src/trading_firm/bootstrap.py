"""Composition root wiring hardened Phase 1 adapters into the pure hexagonal domain layer.

Enforces:
- Paper mode by default. Live mode requires:
    1. firm.mode == "live"
    2. firm.live_acknowledged == True
    3. env TRADING_FIRM_LIVE_CONFIRM == "I_ACCEPT_REAL_RISK"
    4. Explicit OWNER_SIGNING_KEY, OWNER_APPROVAL_KEY, ACTOR_SIGNING_KEY, AUDIT_SIGNING_KEY in env
- Separate signing keys for OWNER vs agents/control layer.
- Split KillSwitch views: Reader/Trigger vs Reset (Reset kept strictly on OwnerHandle).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from trading_firm.adapters.audit_anchor_file import AppendOnlyFileAnchor
from trading_firm.adapters.audit_sqlite import SqliteAuditLog
from trading_firm.adapters.broker_paper_decimal import DecimalPaperBroker
from trading_firm.adapters.clock import SystemClock
from trading_firm.adapters.idempotency_sqlite import SqliteIdempotencyStore, SqliteUsedApprovalStore
from trading_firm.adapters.kill_switch_file import FileKillSwitchStore
from trading_firm.adapters.reconciliation import LedgerReconciliationAdapter
from trading_firm.adapters.secrets_env import EnvSecretProvider
from trading_firm.adapters.signing_ed25519 import Ed25519OwnerSigner, Ed25519SignatureVerifier
from trading_firm.config import FirmConfig
from trading_firm.domain.auth import ActorTokenService, ApprovalVerifier
from trading_firm.domain.kill_switch import KillSwitchService
from trading_firm.domain.order_gate import OrderGate
from trading_firm.domain.types import (
    ActorRole,
    AuthenticatedActor,
    PermissionAction,
)
from trading_firm.ports.clock import ClockPort
from trading_firm.ports.kill_switch import KillSwitchReader, KillSwitchReset, KillSwitchTrigger


class LiveModeGuardError(RuntimeError):
    """Raised when live mode is requested without every explicit acknowledgement and secret key."""


def enforce_mode_safety(cfg: FirmConfig) -> None:
    if cfg.firm.mode == "paper":
        return
    if not cfg.firm.live_acknowledged:
        raise LiveModeGuardError("Live mode blocked: config firm.live_acknowledged must be true")
    if os.environ.get("TRADING_FIRM_LIVE_CONFIRM", "").strip() != "I_ACCEPT_REAL_RISK":
        raise LiveModeGuardError(
            "Live mode blocked: env TRADING_FIRM_LIVE_CONFIRM must equal 'I_ACCEPT_REAL_RISK'"
        )
    if not cfg.risk_limits.enforce_market_hours:
        raise LiveModeGuardError("Live mode blocked: enforce_market_hours must be true in live mode")
    if not cfg.risk_limits.require_owner_approval:
        raise LiveModeGuardError("Live mode blocked: require_owner_approval must be true in live mode")
    if cfg.firm.allow_dev_self_sign:
        raise LiveModeGuardError("Live mode blocked: firm.allow_dev_self_sign must be false in live mode")
    if not os.environ.get("TRADING_FIRM_OWNER_PUBLIC_KEY", "").strip():
        raise LiveModeGuardError(
            "Live mode blocked: TRADING_FIRM_OWNER_PUBLIC_KEY (Ed25519 public key) must be set"
        )
    if not cfg.strategy.require_provider_receipt:
        raise LiveModeGuardError(
            "Live mode blocked: strategy.require_provider_receipt must be true in live mode (F4)"
        )


@dataclass(frozen=True)
class OwnerControlHandle:
    """Privileged Owner capability object — NEVER passed to agents or OrderGate."""

    actor: AuthenticatedActor
    kill_switch_reset: KillSwitchReset
    kill_switch_trigger: KillSwitchTrigger
    # None when server holds ONLY the external Owner Ed25519 public key (production invariant).
    approval_signer: Ed25519OwnerSigner | None
    approval_verifier: ApprovalVerifier


@dataclass(frozen=True)
class HardenedControlPlane:
    clock: ClockPort
    secrets: EnvSecretProvider
    audit_log: SqliteAuditLog
    anchor: AppendOnlyFileAnchor
    kill_switch_service: KillSwitchService
    kill_switch_reader: KillSwitchReader
    kill_switch_trigger: KillSwitchTrigger
    token_service: ActorTokenService
    order_gate: OrderGate
    reconciliation: LedgerReconciliationAdapter
    idempotency: SqliteIdempotencyStore
    used_approvals: SqliteUsedApprovalStore
    control_actor: AuthenticatedActor
    owner_handle: OwnerControlHandle
    mode: str
    account_id: str


def build_control_plane(
    cfg: FirmConfig,
    *,
    clock: ClockPort | None = None,
    known_symbols: frozenset[str] = frozenset(),
    db_path: Path | None = None,
    kill_switch_path: Path | None = None,
    anchor_path: Path | None = None,
    owner_public_key_b64: str | None = None,
) -> HardenedControlPlane:
    enforce_mode_safety(cfg)
    is_paper = cfg.firm.mode == "paper"
    account_id = os.environ.get("TRADING_FIRM_ACCOUNT_ID", f"{cfg.firm.mode}_default").strip() or f"{cfg.firm.mode}_default"
    clk = clock or SystemClock()
    secrets = EnvSecretProvider(allow_dev_ephemeral=is_paper)

    token_service = ActorTokenService(
        owner_key=secrets.get_bytes("OWNER_SIGNING_KEY"),
        agent_key=secrets.get_bytes("ACTOR_SIGNING_KEY"),
    )
    audit_key = secrets.get_bytes("AUDIT_SIGNING_KEY")

    # Ed25519 owner-side approval verification: OrderGate receives ONLY the public key verifier.
    owner_signer: Ed25519OwnerSigner | None = None
    sig_verifier = (
        Ed25519SignatureVerifier.from_base64(owner_public_key_b64)
        if owner_public_key_b64
        else Ed25519SignatureVerifier.from_env()
    )
    if sig_verifier is None:
        if not is_paper or not cfg.firm.allow_dev_self_sign:
            raise LiveModeGuardError(
                "Owner Ed25519 public key required: set TRADING_FIRM_OWNER_PUBLIC_KEY "
                "(or set firm.allow_dev_self_sign=true explicitly in paper mode only)."
            )
        # Paper-only ephemeral keypair created ONLY when explicitly opted in (audited on every sign).
        owner_signer = Ed25519OwnerSigner.generate()
        sig_verifier = owner_signer.verifier()
    approval_verifier = ApprovalVerifier(
        sig_verifier,
        expected_mode=cfg.firm.mode,
        expected_account=account_id,
    )

    resolved_db = Path(db_path) if db_path else cfg.db_file
    resolved_ks = Path(kill_switch_path) if kill_switch_path else cfg.kill_switch_path
    resolved_anchor = Path(anchor_path) if anchor_path else cfg.audit_anchor_path

    anchor = AppendOnlyFileAnchor(resolved_anchor)
    audit_log = SqliteAuditLog(
        db_path=resolved_db,
        signing_key=audit_key,
        clock=clk,
        anchor_port=anchor,
    )
    ks_store = FileKillSwitchStore(resolved_ks, enforce_strict_mode=True)
    ks_service = KillSwitchService(
        store=ks_store,
        clock=clk,
        token_service=token_service,
        audit_log=audit_log,
        error_threshold=cfg.risk_limits.auto_trip_on_error_count,
        error_window_seconds=cfg.risk_limits.auto_trip_error_window_seconds,
    )
    if not resolved_ks.exists():
        from trading_firm.domain.types import KillSwitchState

        ks_store.write(KillSwitchState(armed=False, source="normal"))

    now = clk.now_utc()
    control_actor = token_service.issue(
        actor_id="control_layer",
        role=ActorRole.CONTROL_LAYER,
        issued_at=now,
        ttl=timedelta(hours=24),
        scopes=frozenset({PermissionAction.TRIGGER_KILL_SWITCH, PermissionAction.READ_DATA}),
        nonce=uuid4().hex,
    )
    owner_actor = token_service.issue(
        actor_id="owner_primary",
        role=ActorRole.OWNER,
        issued_at=now,
        ttl=timedelta(hours=24),
        scopes=frozenset(
            {
                PermissionAction.TRIGGER_KILL_SWITCH,
                PermissionAction.RESET_KILL_SWITCH,
                PermissionAction.APPROVE_ORDERS,
                PermissionAction.CLOSE_ALL_POSITIONS,
                PermissionAction.CHANGE_RISK_LIMITS,
            }
        ),
        nonce=uuid4().hex,
    )

    cost_schedules = cfg.to_domain_cost_schedules()
    risk_limits = cfg.to_domain_risk_limits()

    # Private BrokerPort — strictly contained inside OrderGate
    broker = DecimalPaperBroker(
        db_path=resolved_db,
        initial_capital_inr=cfg.to_decimal_capital(),
        cost_schedules=cost_schedules,
        clock=clk,
    )
    idempotency = SqliteIdempotencyStore(resolved_db)
    used_approvals = SqliteUsedApprovalStore(resolved_db)
    reconciliation = LedgerReconciliationAdapter(clk)
    # Initial reconciliation against broker ledger at startup
    snap = broker.get_snapshot()
    reconciliation.set_expected_positions({p.symbol: p.quantity for p in snap.positions})
    reconciliation.reconcile_now({p.symbol: p.quantity for p in snap.positions})

    gate = OrderGate(
        broker=broker,
        kill_switch_reader=ks_service.reader,
        kill_switch_trigger=ks_service.triggerer,
        control_actor=control_actor,
        token_service=token_service,
        approval_signer=approval_verifier,
        used_approvals=used_approvals,
        idempotency_store=idempotency,
        atomic_claim=idempotency,
        reconciliation=reconciliation,
        audit_log=audit_log,
        clock=clk,
        limits=risk_limits,
        known_symbols=known_symbols,
    )
    owner_handle = OwnerControlHandle(
        actor=owner_actor,
        kill_switch_reset=ks_service.resetter,
        kill_switch_trigger=ks_service.triggerer,
        approval_signer=owner_signer,
        approval_verifier=approval_verifier,
    )
    return HardenedControlPlane(
        clock=clk,
        secrets=secrets,
        audit_log=audit_log,
        anchor=anchor,
        kill_switch_service=ks_service,
        kill_switch_reader=ks_service.reader,
        kill_switch_trigger=ks_service.triggerer,
        token_service=token_service,
        order_gate=gate,
        reconciliation=reconciliation,
        idempotency=idempotency,
        used_approvals=used_approvals,
        control_actor=control_actor,
        owner_handle=owner_handle,
        mode=cfg.firm.mode,
        account_id=account_id,
    )
