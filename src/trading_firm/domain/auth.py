"""Authenticated actor tokens, RBAC matrix (all 6 departments), and Owner-signed ApprovedOrder."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from trading_firm.domain.types import (
    ActorIdentity,
    ActorRole,
    ApprovedOrder,
    AuthenticatedActor,
    OrderRequest,
    PermissionAction,
)

if TYPE_CHECKING:
    from trading_firm.ports.signing import SignatureVerifierPort

# Exact PDF Part 2 matrix across Owner > CEO > all 6 departments
PERMISSION_MATRIX: dict[PermissionAction, frozenset[ActorRole]] = {
    PermissionAction.ASSIGN_TASKS: frozenset({ActorRole.OWNER, ActorRole.CEO}),
    PermissionAction.STOP_AGENT: frozenset({ActorRole.OWNER, ActorRole.CEO}),
    PermissionAction.READ_DATA: frozenset(
        {
            ActorRole.OWNER,
            ActorRole.CEO,
            ActorRole.RESEARCH_DEPT,
            ActorRole.SENTIMENT_DEPT,
            ActorRole.CODING_DEPT,
            ActorRole.BACKTEST_DEPT,
            ActorRole.DEPLOYMENT_DEPT,
            ActorRole.EXECUTION_DEPT,
            ActorRole.CONTROL_LAYER,
        }
    ),
    PermissionAction.WRITE_REPORTS: frozenset(
        {
            ActorRole.OWNER,
            ActorRole.CEO,
            ActorRole.RESEARCH_DEPT,
            ActorRole.SENTIMENT_DEPT,
            ActorRole.CODING_DEPT,
            ActorRole.BACKTEST_DEPT,
            ActorRole.DEPLOYMENT_DEPT,
            ActorRole.EXECUTION_DEPT,
            ActorRole.CONTROL_LAYER,
        }
    ),
    PermissionAction.PROPOSE_ORDERS: frozenset(
        {ActorRole.OWNER, ActorRole.CEO, ActorRole.EXECUTION_DEPT}
    ),
    PermissionAction.APPROVE_ORDERS: frozenset({ActorRole.OWNER}),
    PermissionAction.CHANGE_RISK_LIMITS: frozenset({ActorRole.OWNER}),
    PermissionAction.DEPLOY_CODE: frozenset({ActorRole.OWNER}),
    PermissionAction.TRIGGER_KILL_SWITCH: frozenset(
        {
            ActorRole.OWNER,
            ActorRole.CEO,
            ActorRole.RESEARCH_DEPT,
            ActorRole.SENTIMENT_DEPT,
            ActorRole.CODING_DEPT,
            ActorRole.BACKTEST_DEPT,
            ActorRole.DEPLOYMENT_DEPT,
            ActorRole.EXECUTION_DEPT,
            ActorRole.CONTROL_LAYER,
        }
    ),
    PermissionAction.RESET_KILL_SWITCH: frozenset({ActorRole.OWNER}),
    PermissionAction.CLOSE_ALL_POSITIONS: frozenset({ActorRole.OWNER}),
    PermissionAction.APPROVE_OWN_WORK: frozenset(),
}


class AuthenticationError(PermissionError):
    """Raised when an actor token or order signature is invalid, expired, or lacks required scope."""


def _canonical_json(data: dict[str, object]) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def _hmac_hex(key: bytes, payload: str) -> str:
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _format_decimal(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value.normalize(), "f")


def compute_order_digest(order: OrderRequest) -> str:
    """Canonical SHA-256 digest binding an approval to the exact immutable order parameters."""
    canonical = _canonical_json(
        {
            "idempotency_key": order.idempotency_key,
            "instrument_type": order.instrument_type.value,
            "last_price": _format_decimal(order.last_price),
            "limit_price": _format_decimal(order.limit_price),
            "order_id": order.order_id,
            "quantity": order.quantity,
            "reference_close": _format_decimal(order.reference_close),
            "side": order.side.value,
            "stop_loss_price": _format_decimal(order.stop_loss_price),
            "symbol": order.symbol,
        }
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _actor_signing_payload(identity: ActorIdentity) -> str:
    return _canonical_json(
        {
            "actor_id": identity.actor_id,
            "expires_at": identity.expires_at.isoformat(),
            "issued_at": identity.issued_at.isoformat(),
            "nonce": identity.nonce,
            "role": identity.role.value,
            "scopes": sorted(s.value for s in identity.scopes),
        }
    )


class ActorTokenService:
    """Signs and verifies actor identities using SEPARATE keys for OWNER vs non-owner roles."""

    def __init__(self, *, owner_key: bytes, agent_key: bytes) -> None:
        if not owner_key or not agent_key:
            raise ValueError("Actor signing keys must be non-empty")
        if hmac.compare_digest(owner_key, agent_key):
            raise ValueError("OWNER signing key must be distinct from agent signing key")
        self._owner_key = owner_key
        self._agent_key = agent_key

    def _key_for_role(self, role: ActorRole) -> bytes:
        return self._owner_key if role == ActorRole.OWNER else self._agent_key

    def issue(
        self,
        *,
        actor_id: str,
        role: ActorRole,
        issued_at: datetime,
        ttl: timedelta,
        scopes: frozenset[PermissionAction],
        nonce: str,
    ) -> AuthenticatedActor:
        if not actor_id or not nonce:
            raise ValueError("actor_id and nonce must be non-empty")
        if ttl <= timedelta(0):
            raise ValueError("ttl must be positive")
        allowed_scopes = {a for a, roles in PERMISSION_MATRIX.items() if role in roles}
        forbidden = scopes - allowed_scopes
        if forbidden:
            raise AuthenticationError(
                f"Role '{role.value}' cannot be granted scope(s): {sorted(s.value for s in forbidden)}"
            )
        identity = ActorIdentity(
            actor_id=actor_id,
            role=role,
            issued_at=issued_at,
            expires_at=issued_at + ttl,
            scopes=scopes,
            nonce=nonce,
        )
        sig = _hmac_hex(self._key_for_role(role), _actor_signing_payload(identity))
        return AuthenticatedActor(identity=identity, signature=sig)

    def verify(
        self,
        actor: AuthenticatedActor,
        required_action: PermissionAction,
        now: datetime,
    ) -> ActorIdentity:
        ident = actor.identity
        expected = _hmac_hex(self._key_for_role(ident.role), _actor_signing_payload(ident))
        if not hmac.compare_digest(actor.signature, expected):
            raise AuthenticationError(f"Invalid signature for actor '{ident.actor_id}'")
        if ident.issued_at > now:
            raise AuthenticationError(f"Actor token for '{ident.actor_id}' is not yet valid")
        if now >= ident.expires_at:
            raise AuthenticationError(f"Actor token for '{ident.actor_id}' has expired")
        if ident.role not in PERMISSION_MATRIX.get(required_action, frozenset()):
            raise AuthenticationError(
                f"Role '{ident.role.value}' is not permitted to perform '{required_action.value}'"
            )
        if required_action not in ident.scopes:
            raise AuthenticationError(
                f"Actor token '{ident.actor_id}' lacks required scope '{required_action.value}'"
            )
        return ident


def _approval_signing_payload(
    *,
    approval_id: str,
    order_digest: str,
    mode: str,
    account: str,
    approved_by: str,
    approved_at: datetime,
    valid_from: datetime,
    expires_at: datetime,
) -> str:
    return _canonical_json(
        {
            "account": account,
            "approval_id": approval_id,
            "approved_at": approved_at.isoformat(),
            "approved_by": approved_by,
            "expires_at": expires_at.isoformat(),
            "mode": mode,
            "order_digest": order_digest,
            "valid_from": valid_from.isoformat(),
        }
    )


def approval_signing_bytes(
    *,
    approval_id: str,
    order_digest: str,
    mode: str,
    account: str,
    approved_by: str,
    approved_at: datetime,
    valid_from: datetime,
    expires_at: datetime,
) -> bytes:
    """Canonical UTF-8 bytes signed by the Owner's Ed25519 private key."""
    return _approval_signing_payload(
        approval_id=approval_id,
        order_digest=order_digest,
        mode=mode,
        account=account,
        approved_by=approved_by,
        approved_at=approved_at,
        valid_from=valid_from,
        expires_at=expires_at,
    ).encode("utf-8")


class ApprovalVerifier:
    """Public-key-only verifier for Owner-signed ApprovedOrder objects (used by OrderGate)."""

    def __init__(
        self,
        verifier: SignatureVerifierPort,
        *,
        expected_mode: str = "paper",
        expected_account: str = "paper_default",
    ) -> None:
        self._verifier = verifier
        self.expected_mode = expected_mode
        self.expected_account = expected_account

    def verify_payload(self, message: bytes, signature_hex: str) -> bool:
        """Verify an owner Ed25519 signature over canonical bytes (e.g. jump waivers)."""
        return self._verifier.verify(message, signature_hex)

    def verify(self, approved: ApprovedOrder, now: datetime) -> tuple[bool, str]:
        actual_digest = compute_order_digest(approved.order)
        if not hmac.compare_digest(approved.order_digest, actual_digest):
            return False, "ApprovedOrder digest does not match order fields (tampered order)"
        if approved.mode != self.expected_mode:
            return False, f"ApprovedOrder mode '{approved.mode}' != expected '{self.expected_mode}'"
        if approved.account != self.expected_account:
            return False, f"ApprovedOrder account '{approved.account}' != expected '{self.expected_account}'"
        valid_from = approved.effective_valid_from
        msg = approval_signing_bytes(
            approval_id=approved.approval_id,
            order_digest=approved.order_digest,
            mode=approved.mode,
            account=approved.account,
            approved_by=approved.approved_by,
            approved_at=approved.approved_at,
            valid_from=valid_from,
            expires_at=approved.expires_at,
        )
        if not self._verifier.verify(msg, approved.owner_signature):
            return False, "ApprovedOrder Ed25519 owner signature verification failed"
        if approved.approved_at > now:
            return False, "ApprovedOrder approved_at is in the future"
        if valid_from > now:
            return False, f"ApprovedOrder '{approved.approval_id}' is not yet valid"
        if now >= approved.expires_at:
            return False, f"ApprovedOrder '{approved.approval_id}' has expired"
        return True, ""


class ApprovalSigner:
    """Legacy HMAC helper kept only for unit tests/non-gate utilities; OrderGate uses Ed25519 ApprovalVerifier."""

    def __init__(self, owner_approval_key: bytes) -> None:
        if not owner_approval_key:
            raise ValueError("owner_approval_key must be non-empty")
        self._key = owner_approval_key

    def sign(
        self,
        *,
        approval_id: str,
        order: OrderRequest,
        owner_id: str,
        approved_at: datetime,
        expires_at: datetime,
        mode: str = "paper",
        account: str = "paper_default",
        valid_from: datetime | None = None,
    ) -> ApprovedOrder:
        if not approval_id or not owner_id:
            raise ValueError("approval_id and owner_id must be non-empty")
        eff_from = valid_from if valid_from is not None else approved_at
        if expires_at <= eff_from:
            raise ValueError("expires_at must be after valid_from")
        digest = compute_order_digest(order)
        sig = _hmac_hex(
            self._key,
            _approval_signing_payload(
                approval_id=approval_id,
                order_digest=digest,
                mode=mode,
                account=account,
                approved_by=owner_id,
                approved_at=approved_at,
                valid_from=eff_from,
                expires_at=expires_at,
            ),
        )
        return ApprovedOrder(
            approval_id=approval_id,
            order=order,
            order_digest=digest,
            approved_by=owner_id,
            approved_at=approved_at,
            expires_at=expires_at,
            owner_signature=sig,
            mode=mode,
            account=account,
            valid_from=eff_from,
        )

    def verify(self, approved: ApprovedOrder, now: datetime) -> tuple[bool, str]:
        actual_digest = compute_order_digest(approved.order)
        if not hmac.compare_digest(approved.order_digest, actual_digest):
            return False, "ApprovedOrder digest does not match order fields (tampered order)"
        eff_from = approved.effective_valid_from
        expected_sig = _hmac_hex(
            self._key,
            _approval_signing_payload(
                approval_id=approved.approval_id,
                order_digest=approved.order_digest,
                mode=approved.mode,
                account=approved.account,
                approved_by=approved.approved_by,
                approved_at=approved.approved_at,
                valid_from=eff_from,
                expires_at=approved.expires_at,
            ),
        )
        if not hmac.compare_digest(approved.owner_signature, expected_sig):
            return False, "ApprovedOrder owner signature verification failed"
        if approved.approved_at > now:
            return False, "ApprovedOrder approved_at is in the future"
        if eff_from > now:
            return False, f"ApprovedOrder '{approved.approval_id}' is not yet valid"
        if now >= approved.expires_at:
            return False, f"ApprovedOrder '{approved.approval_id}' has expired"
        return True, ""
