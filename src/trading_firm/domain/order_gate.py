"""Pure hexagonal OrderGate — the ONLY component holding BrokerPort.

Enforces:
- Split KillSwitchReader + KillSwitchTrigger (never KillSwitchReset!).
- Owner-signed, single-use, expiring ApprovedOrder verified via ApprovalSigner & UsedApprovalStorePort.
- Persistent IdempotencyStorePort (SQLite by default) with CLAIMED -> EXECUTED/RELEASED lifecycle.
- Composable Decimal RiskChecks including market hours, price bands, max order value, and reconciliation.
- Declarative AUTO_TRIP_POLICIES driving automatic kill switch trips.
- Authenticated Owner-only close_all_positions() with explicit confirmation phrase.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import threading
from collections import deque
from decimal import Decimal

from trading_firm.domain.auth import ActorTokenService, ApprovalSigner, ApprovalVerifier
from trading_firm.domain.auto_trip import rules_requiring_trip
from trading_firm.domain.risk_checks import DEFAULT_RISK_CHECKS, OrderCheckContext, RiskCheckFn
from trading_firm.domain.types import (
    ActorRole,
    ApprovedOrder,
    AuthenticatedActor,
    DomainEvent,
    Fill,
    MonotonicSeconds,
    OrderCheckResult,
    OrderRequest,
    OrderSide,
    PermissionAction,
    PortfolioSnapshot,
    RiskLimits,
)
from trading_firm.ports.audit import AuditLogPort
from trading_firm.ports.broker import BrokerPort
from trading_firm.ports.clock import ClockPort
from trading_firm.ports.idempotency import (
    AtomicOrderClaimPort,
    IdempotencyStorePort,
    UsedApprovalStorePort,
)
from trading_firm.ports.kill_switch import KillSwitchReader, KillSwitchTrigger
from trading_firm.ports.reconciliation import ReconciliationPort

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def verify_evidence_integrity(evidence_content: str, expected_hash: str) -> bool:
    """Verify SHA-256 integrity of persisted owner-override evidence content."""
    if not _SHA256_HEX_RE.fullmatch(expected_hash):
        return False
    computed = hashlib.sha256(evidence_content.encode("utf-8")).hexdigest()
    return hmac.compare_digest(computed, expected_hash.lower())


class OrderRejectedError(RuntimeError):
    """Raised when the deterministic OrderGate rejects an order."""

    def __init__(self, result: OrderCheckResult) -> None:
        self.result = result
        super().__init__(f"Order rejected by OrderGate: {'; '.join(result.reasons)}")


class OrderGate:
    """Deterministic plain-code gatekeeper holding the sole BrokerPort reference."""

    def __init__(
        self,
        *,
        broker: BrokerPort,
        kill_switch_reader: KillSwitchReader,
        kill_switch_trigger: KillSwitchTrigger,
        control_actor: AuthenticatedActor,
        token_service: ActorTokenService,
        approval_signer: ApprovalVerifier | ApprovalSigner,
        used_approvals: UsedApprovalStorePort,
        idempotency_store: IdempotencyStorePort,
        reconciliation: ReconciliationPort,
        audit_log: AuditLogPort,
        clock: ClockPort,
        limits: RiskLimits,
        known_symbols: frozenset[str] = frozenset(),
        risk_checks: tuple[RiskCheckFn, ...] = DEFAULT_RISK_CHECKS,
        atomic_claim: AtomicOrderClaimPort | None = None,
    ) -> None:
        self._broker = broker
        self._ks_reader = kill_switch_reader
        self._ks_trigger = kill_switch_trigger
        self._control_actor = control_actor
        self._tokens = token_service
        self._approval_signer = approval_signer
        self._used_approvals = used_approvals
        self._idempotency = idempotency_store
        self._atomic_claim = atomic_claim
        self._reconciliation = reconciliation
        self._audit = audit_log
        self._clock = clock
        self._limits = limits
        self._known_symbols = known_symbols
        self._risk_checks = risk_checks

        self._lock = threading.Lock()
        self._recent_ops_mono: deque[MonotonicSeconds] = deque()
        self._daily_order_count = 0
        self._day = self._clock.now_utc().date().isoformat()

    def _roll_day_and_ops(self) -> tuple[int, int]:
        today = self._clock.now_utc().date().isoformat()
        if today != self._day:
            self._day = today
            self._daily_order_count = 0
        mono_now = self._clock.monotonic()
        while self._recent_ops_mono and mono_now - self._recent_ops_mono[0] > 1.0:
            self._recent_ops_mono.popleft()
        return len(self._recent_ops_mono), self._daily_order_count

    def get_snapshot(
        self, latest_prices: dict[str, Decimal] | None = None
    ) -> PortfolioSnapshot:
        return self._broker.get_snapshot(latest_prices)

    def get_fills(self, limit: int = 100) -> list[Fill]:
        return self._broker.get_fills(limit=limit)

    def get_order_status(self, order_id: str) -> object:
        return self._broker.get_order_status(order_id)

    def _record_recovery_conflict(self, key: str, order_id: str, exc: Exception) -> str:
        rec = self._idempotency.get_record(key)
        actual = rec["status"] if rec is not None else "MISSING"
        self._audit.append(
            DomainEvent(
                event_type="order_recovery_cas_conflict",
                actor_id="control_layer",
                actor_role=ActorRole.CONTROL_LAYER,
                payload={
                    "idempotency_key": key,
                    "order_id": order_id,
                    "winning_status": actual,
                    "error": str(exc),
                },
                severity="WARNING",
            )
        )
        return actual

    def resolve_unresolved_orders(self) -> list[tuple[str, str]]:
        """Resolve unresolved keys strictly via authoritative ``broker.get_order_status``.

        Uses conditional CAS updates so stale recovery workers never overwrite terminal states
        such as ``OWNER_OVERRIDDEN_NOT_FILLED``, ``EXECUTED``, or ``CONFIRMED_REJECTED``.
        """
        from trading_firm.domain.types import BrokerOrderStatus

        now = self._clock.now_utc()
        outcomes: list[tuple[str, str]] = []
        for key, order_id, _status in self._idempotency.list_unresolved():
            try:
                lookup = self._broker.get_order_status(order_id)
            except Exception as exc:  # noqa: BLE001
                try:
                    self._idempotency.mark_unknown(key)
                except ValueError as cas_exc:
                    outcomes.append((key, self._record_recovery_conflict(key, order_id, cas_exc)))
                    continue
                self._audit.append(
                    DomainEvent(
                        event_type="order_recovery_lookup_error",
                        actor_id="control_layer",
                        actor_role=ActorRole.CONTROL_LAYER,
                        payload={"idempotency_key": key, "order_id": order_id, "error": str(exc)},
                        severity="CRITICAL",
                    )
                )
                outcomes.append((key, "UNKNOWN_EXECUTION"))
                continue
            try:
                if lookup.status == BrokerOrderStatus.FILLED and lookup.fill is not None:
                    self._idempotency.mark_executed(key, lookup.fill.fill_id, now)
                    self._audit.append(
                        DomainEvent(
                            event_type="order_recovered_filled",
                            actor_id="control_layer",
                            actor_role=ActorRole.CONTROL_LAYER,
                            payload={"idempotency_key": key, "order_id": order_id, "fill_id": lookup.fill.fill_id},
                        )
                    )
                    outcomes.append((key, "EXECUTED"))
                elif lookup.status == BrokerOrderStatus.REJECTED:
                    self._idempotency.mark_confirmed_rejected(key, lookup.reason or "broker_rejected", now)
                    self._audit.append(
                        DomainEvent(
                            event_type="order_recovered_rejected",
                            actor_id="control_layer",
                            actor_role=ActorRole.CONTROL_LAYER,
                            payload={"idempotency_key": key, "order_id": order_id, "reason": lookup.reason},
                            severity="WARNING",
                        )
                    )
                    outcomes.append((key, "CONFIRMED_REJECTED"))
                else:
                    # WORKING, UNAVAILABLE, or NOT_FOUND after submission MUST stay UNKNOWN_EXECUTION (F5).
                    self._idempotency.mark_unknown(key)
                    outcomes.append((key, "UNKNOWN_EXECUTION"))
            except ValueError as cas_exc:
                outcomes.append((key, self._record_recovery_conflict(key, order_id, cas_exc)))
        return outcomes

    def owner_resolve_unknown(
        self,
        owner: AuthenticatedActor,
        idempotency_key: str,
        *,
        confirm_not_filled: bool,
        note: str,
        evidence_ref: str,
        evidence_payload: str = "",
        evidence_hash: str = "",
    ) -> str:
        """Record an explicit OWNER_OVERRIDE for an UNKNOWN_EXECUTION record atomically with audit.

        Never trusts caller-supplied hashes: computes SHA-256 internally over actual verifiable
        ``evidence_payload``, rejects empty content or mismatched hashes, persists the content
        and hash alongside ``broker_verified=False``, and writes state + signed audit together
        in ONE transaction (or durable transactional outbox for separate audit backends).
        """
        now = self._clock.now_utc()
        ident = self._tokens.verify(owner, PermissionAction.APPROVE_ORDERS, now)
        ref = evidence_ref.strip()
        reason = note.strip()
        content = evidence_payload
        if not confirm_not_filled or not reason or not ref or not content.strip():
            raise ValueError(
                "confirm_not_filled=True, non-empty note, non-empty evidence_ref, and non-empty evidence_payload are required"
            )
        computed_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        supplied = evidence_hash.strip()
        if supplied and not verify_evidence_integrity(content, supplied):
            raise ValueError(
                "Supplied evidence_hash is invalid or does not match SHA-256(evidence_payload)"
            )
        audit_event = DomainEvent(
            event_type="owner_overrode_unknown_order",
            actor_id=ident.actor_id,
            actor_role=ident.role,
            payload={
                "idempotency_key": idempotency_key,
                "decision": "OWNER_OVERRIDDEN_NOT_FILLED",
                "resolution_kind": "OWNER_OVERRIDE",
                "broker_verified": False,
                "evidence_ref": ref,
                "evidence_hash": computed_hash,
                "evidence_hash_alg": "sha256",
                "evidence_content": content,
                "reason": reason,
                "resolved_at": now.isoformat(),
            },
            severity="WARNING",
        )
        self._idempotency.mark_owner_override_with_audit(
            idempotency_key,
            evidence_ref=ref,
            evidence_hash=computed_hash,
            evidence_content=content,
            resolved_by=ident.actor_id,
            reason=reason,
            at=now,
            audit_log=self._audit,
            audit_event=audit_event,
        )
        return computed_hash

    def reconcile(self) -> tuple[bool, tuple[str, ...]]:
        snap = self._broker.get_snapshot()
        actual = {p.symbol: p.quantity for p in snap.positions if p.quantity != 0}
        status = self._reconciliation.reconcile_now(actual)
        self._audit.append(
            DomainEvent(
                event_type="position_reconciliation",
                actor_id="control_layer",
                actor_role=ActorRole.CONTROL_LAYER,
                payload={"matched": status.matched, "mismatches": list(status.mismatches)},
                severity="INFO" if status.matched else "CRITICAL",
            )
        )
        if not status.matched:
            self._ks_trigger.trigger(
                self._control_actor,
                f"Auto-tripped POSITION_MISMATCH: {'; '.join(status.mismatches)}",
                source="auto_risk",
            )
        return status.matched, status.mismatches

    def _build_context(
        self,
        order: OrderRequest,
        approved: ApprovedOrder | None,
        latest_prices: dict[str, Decimal] | None,
    ) -> OrderCheckContext:
        now = self._clock.now_utc()
        if approved is not None:
            sig_ok, sig_err = self._approval_signer.verify(approved, now)
            used = self._used_approvals.is_used(approved.approval_id)
        else:
            sig_ok, sig_err, used = False, "", False

        with self._lock:
            ops_count, daily_count = self._roll_day_and_ops()

        return OrderCheckContext(
            order=order,
            approved=approved,
            approval_valid=sig_ok,
            approval_error=sig_err,
            approval_already_used=used,
            kill_switch_state=self._ks_reader.get_state(),
            limits=self._limits,
            known_symbols=self._known_symbols,
            snapshot=self._broker.get_snapshot(latest_prices),
            now_utc=now,
            is_duplicate_key=self._idempotency.exists(order.idempotency_key),
            recent_ops_count=ops_count,
            daily_order_count=daily_count,
            reconciliation=self._reconciliation.latest_status(),
        )

    def validate(
        self,
        approved: ApprovedOrder,
        *,
        latest_prices: dict[str, Decimal] | None = None,
    ) -> OrderCheckResult:
        ctx = self._build_context(approved.order, approved, latest_prices)
        outcomes = tuple(check(ctx) for check in self._risk_checks)
        failed = [o.rule_id for o in outcomes if not o.passed]
        trip_rules = rules_requiring_trip(failed)
        return OrderCheckResult(allowed=not failed, outcomes=outcomes, trip_rules=trip_rules)

    def _handle_trip_rules(self, result: OrderCheckResult, order: OrderRequest) -> None:
        if not result.trip_rules:
            return
        names = ", ".join(r.value for r in result.trip_rules)
        self._ks_trigger.trigger(
            self._control_actor,
            f"Auto-tripped by policy rule(s) [{names}]: {'; '.join(result.reasons)}",
            source="auto_risk",
            run_id=order.run_id,
        )

    def execute(
        self,
        approved: ApprovedOrder,
        *,
        latest_prices: dict[str, Decimal] | None = None,
    ) -> Fill:
        order = approved.order
        result = self.validate(approved, latest_prices=latest_prices)
        if not result.allowed:
            self._handle_trip_rules(result, order)
            self._audit.append(
                DomainEvent(
                    event_type="order_rejected",
                    actor_id="control_layer",
                    actor_role=ActorRole.CONTROL_LAYER,
                    payload={
                        "order_id": order.order_id,
                        "approval_id": approved.approval_id,
                        "symbol": order.symbol,
                        "side": order.side.value,
                        "quantity": order.quantity,
                        "reasons": result.reasons,
                        "trip_rules": [r.value for r in result.trip_rules],
                    },
                    severity="WARNING",
                    run_id=order.run_id,
                )
            )
            raise OrderRejectedError(result)

        now = self._clock.now_utc()
        # Atomically claim idempotency key AND consume single-use approval ID BEFORE sending
        if self._atomic_claim is not None:
            ok, _reason = self._atomic_claim.claim_and_consume(
                idempotency_key=order.idempotency_key,
                order_id=order.order_id,
                approval_id=approved.approval_id if self._limits.require_owner_approval else None,
                order_digest=approved.order_digest if self._limits.require_owner_approval else None,
                now=now,
            )
            if not ok:
                res = self.validate(approved, latest_prices=latest_prices)
                raise OrderRejectedError(res)
        else:
            if not self._idempotency.try_claim(order.idempotency_key, order.order_id, now):
                res = self.validate(approved, latest_prices=latest_prices)
                raise OrderRejectedError(res)

            if self._limits.require_owner_approval and not self._used_approvals.try_consume(
                approved.approval_id, approved.order_digest, now
            ):
                self._idempotency.release(order.idempotency_key)
                res = self.validate(approved, latest_prices=latest_prices)
                raise OrderRejectedError(res)

        self._idempotency.mark_in_flight(order.idempotency_key, self._clock.now_utc())
        try:
            fill = self._broker.place_order(order)
        except Exception as exc:  # noqa: BLE001
            # Mark UNKNOWN_EXECUTION instead of releasing: ambiguous outcomes are NEVER auto-retried.
            self._idempotency.mark_unknown(order.idempotency_key)
            self._ks_trigger.record_execution_error(str(exc))
            raise

        self._idempotency.mark_executed(order.idempotency_key, fill.fill_id, self._clock.now_utc())
        with self._lock:
            self._roll_day_and_ops()
            self._recent_ops_mono.append(self._clock.monotonic())
            self._daily_order_count += 1

        self._ks_trigger.clear_error_streak()
        self._audit.append(
            DomainEvent(
                event_type="order_executed",
                actor_id="control_layer",
                actor_role=ActorRole.CONTROL_LAYER,
                payload={
                    "order_id": order.order_id,
                    "approval_id": approved.approval_id,
                    "fill_id": fill.fill_id,
                    "symbol": fill.symbol,
                    "side": fill.side.value,
                    "quantity": fill.quantity,
                    "requested_price": str(fill.requested_price),
                    "fill_price": str(fill.fill_price),
                    "charges_inr": str(fill.total_charges_inr),
                    "slippage_bps": str(fill.slippage_bps),
                },
                run_id=order.run_id,
            )
        )
        return fill

    def close_all_positions(
        self,
        owner: AuthenticatedActor,
        confirmation: str,
        latest_prices: dict[str, Decimal] | None = None,
    ) -> list[Fill]:
        now = self._clock.now_utc()
        ident = self._tokens.verify(owner, PermissionAction.CLOSE_ALL_POSITIONS, now)
        if confirmation.strip() != "CONFIRM CLOSE ALL":
            raise ValueError("Explicit confirmation phrase 'CONFIRM CLOSE ALL' is required.")

        snap = self._broker.get_snapshot(latest_prices)
        fills: list[Fill] = []
        ts_ms = int(now.timestamp() * 1000)
        for pos in snap.positions:
            if pos.quantity <= 0:
                continue
            px = (latest_prices or {}).get(pos.symbol, pos.last_price)
            sell = OrderRequest(
                order_id=f"closeall_{pos.symbol}_{ts_ms}",
                idempotency_key=f"closeall_{pos.symbol}_{ts_ms}",
                symbol=pos.symbol,
                side=OrderSide.SELL,
                quantity=pos.quantity,
                limit_price=px,
                last_price=px,
                data_timestamp=now,
                reason="Owner-confirmed emergency Close All Positions",
            )
            if self._idempotency.try_claim(sell.idempotency_key, sell.order_id, now):
                self._idempotency.mark_in_flight(sell.idempotency_key, now)
                try:
                    fill = self._broker.place_order(sell)
                except Exception as exc:  # noqa: BLE001
                    self._idempotency.mark_unknown(sell.idempotency_key)
                    self._ks_trigger.record_execution_error(str(exc))
                    raise
                self._idempotency.mark_executed(sell.idempotency_key, fill.fill_id, now)
                fills.append(fill)

        self._audit.append(
            DomainEvent(
                event_type="close_all_positions_executed",
                actor_id=ident.actor_id,
                actor_role=ident.role,
                payload={"fills_count": len(fills), "symbols": [f.symbol for f in fills]},
                severity="CRITICAL",
            )
        )
        return fills
