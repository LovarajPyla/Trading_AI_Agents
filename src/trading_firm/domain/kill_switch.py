"""Split KillSwitch service exposing narrow Reader, Trigger, and Reset views (ISP).

- Fail-closed: any read/parse/permission/schema error returns armed=True (source="fail_closed").
- Rolling error window uses injected ClockPort.monotonic() so old errors do not accumulate forever.
- Triggering cancels pending orders via optional callback and NEVER sells holdings.
- Resetting requires a verified AuthenticatedActor with OWNER role and RESET_KILL_SWITCH scope.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, timedelta

from trading_firm.domain.auth import ActorTokenService, AuthenticationError
from trading_firm.domain.auto_trip import AUTO_TRIP_POLICIES
from trading_firm.domain.types import (
    ActorRole,
    AuthenticatedActor,
    AutoTripRuleId,
    DomainEvent,
    KillSwitchState,
    PermissionAction,
)
from trading_firm.ports.audit import AuditLogPort
from trading_firm.ports.clock import ClockPort
from trading_firm.ports.kill_switch import (
    KillSwitchReader,
    KillSwitchReset,
    KillSwitchStorePort,
    KillSwitchTrigger,
)


class KillSwitchTrippedError(RuntimeError):
    """Raised when an operation attempts to run while the kill switch is armed."""


class _ReaderView:
    def __init__(self, svc: KillSwitchService) -> None:
        self._svc = svc

    def get_state(self) -> KillSwitchState:
        return self._svc.get_state()

    def is_armed(self) -> bool:
        return self._svc.is_armed()

    def ensure_disarmed(self, context: str = "operation") -> None:
        self._svc.ensure_disarmed(context)


class _TriggerView:
    def __init__(self, svc: KillSwitchService) -> None:
        self._svc = svc

    def trigger(
        self,
        actor: AuthenticatedActor,
        reason: str,
        *,
        source: str = "auto_risk",
        run_id: str | None = None,
    ) -> KillSwitchState:
        return self._svc.trigger(actor, reason, source=source, run_id=run_id)

    def record_execution_error(self, error_detail: str) -> KillSwitchState | None:
        return self._svc.record_execution_error(error_detail)

    def clear_error_streak(self) -> None:
        self._svc.clear_error_streak()


class _ResetView:
    def __init__(self, svc: KillSwitchService) -> None:
        self._svc = svc

    def reset(self, owner: AuthenticatedActor, note: str) -> KillSwitchState:
        return self._svc.reset(owner, note)


class KillSwitchService:
    """Backing implementation split into separate Reader, Trigger, and Reset capability objects."""

    def __init__(
        self,
        *,
        store: KillSwitchStorePort,
        clock: ClockPort,
        token_service: ActorTokenService,
        audit_log: AuditLogPort,
        error_threshold: int | None = None,
        error_window_seconds: int | None = None,
        on_trigger_cancel_pending: Callable[[str], int] | None = None,
    ) -> None:
        policy = AUTO_TRIP_POLICIES[AutoTripRuleId.CONSECUTIVE_EXECUTION_ERRORS]
        self._store = store
        self._clock = clock
        self._tokens = token_service
        self._audit = audit_log
        self._error_threshold = error_threshold if error_threshold is not None else policy.threshold_count
        self._error_window_seconds = (
            error_window_seconds if error_window_seconds is not None else policy.window_seconds
        )
        self._on_trigger_cancel_pending = on_trigger_cancel_pending
        self._lock = threading.Lock()

        # Public narrow views enforcing least privilege (ISP)
        self.reader: KillSwitchReader = _ReaderView(self)
        self.triggerer: KillSwitchTrigger = _TriggerView(self)
        self.resetter: KillSwitchReset = _ResetView(self)

    def set_cancel_pending_callback(self, cb: Callable[[str], int]) -> None:
        self._on_trigger_cancel_pending = cb

    def get_state(self) -> KillSwitchState:
        try:
            return self._store.read()
        except Exception as exc:  # noqa: BLE001 — intentionally fail-closed on any store error
            return KillSwitchState(
                armed=True,
                reason=f"Kill switch unreadable ({exc}) — failing closed",
                triggered_by="system",
                triggered_at=self._clock.now_utc(),
                source="fail_closed",
            )

    def is_armed(self) -> bool:
        return self.get_state().armed

    def ensure_disarmed(self, context: str = "operation") -> None:
        state = self.get_state()
        if state.armed:
            raise KillSwitchTrippedError(
                f"Blocked {context}: KILL SWITCH IS ARMED ({state.reason or 'armed'})"
            )

    def trigger(
        self,
        actor: AuthenticatedActor,
        reason: str,
        *,
        source: str = "auto_risk",
        run_id: str | None = None,
    ) -> KillSwitchState:
        now = self._clock.now_utc()
        try:
            ident = self._tokens.verify(actor, PermissionAction.TRIGGER_KILL_SWITCH, now)
        except AuthenticationError as exc:
            self._audit.append(
                DomainEvent(
                    event_type="auth_denied",
                    actor_id=actor.identity.actor_id,
                    actor_role=actor.identity.role,
                    payload={"action": "trigger_kill_switch", "error": str(exc)},
                    severity="CRITICAL",
                    run_id=run_id,
                )
            )
            raise

        with self._lock:
            cancelled = 0
            if self._on_trigger_cancel_pending is not None:
                try:
                    cancelled = int(self._on_trigger_cancel_pending(reason))
                except Exception as exc:  # noqa: BLE001
                    self._audit.append(
                        DomainEvent(
                            event_type="kill_switch_cancel_pending_error",
                            actor_id="control_layer",
                            actor_role=ActorRole.CONTROL_LAYER,
                            payload={"error": str(exc)},
                            severity="ERROR",
                            run_id=run_id,
                        )
                    )
            current = self.get_state()
            new_state = KillSwitchState(
                armed=True,
                reason=reason,
                triggered_by=ident.actor_id,
                triggered_at=now,
                source=source,
                cancelled_pending_orders=cancelled,
                error_timestamps_utc=(
                    current.error_timestamps_utc if current.source != "fail_closed" else ()
                ),
            )
            self._store.write(new_state)

        self._audit.append(
            DomainEvent(
                event_type="kill_switch_triggered",
                actor_id=ident.actor_id,
                actor_role=ident.role,
                payload={
                    "reason": reason,
                    "source": source,
                    "cancelled_pending_orders": cancelled,
                    "holdings_sold": False,
                },
                severity="CRITICAL",
                run_id=run_id,
            )
        )
        return new_state

    def record_execution_error(self, error_detail: str) -> KillSwitchState | None:
        now = self._clock.now_utc().astimezone(UTC)
        cutoff = now - timedelta(seconds=self._error_window_seconds)
        with self._lock:
            state = self.get_state()
            if state.armed:
                return state
            recent = tuple(
                ts.astimezone(UTC) for ts in state.error_timestamps_utc if ts.astimezone(UTC) >= cutoff
            ) + (now,)
            updated = KillSwitchState(
                armed=False,
                source=state.source,
                error_timestamps_utc=recent,
            )
            self._store.write(updated)
            count = len(recent)

        self._audit.append(
            DomainEvent(
                event_type="execution_error_recorded",
                actor_id="control_layer",
                actor_role=ActorRole.CONTROL_LAYER,
                payload={
                    "error": error_detail,
                    "errors_in_window": count,
                    "threshold": self._error_threshold,
                    "window_seconds": self._error_window_seconds,
                },
                severity="WARNING",
            )
        )
        if count >= self._error_threshold:
            with self._lock:
                cancelled = (
                    int(self._on_trigger_cancel_pending("consecutive_execution_errors"))
                    if self._on_trigger_cancel_pending
                    else 0
                )
                tripped = KillSwitchState(
                    armed=True,
                    reason=(
                        f"Auto-tripped: {count} execution errors within "
                        f"{self._error_window_seconds}s ({error_detail})"
                    ),
                    triggered_by="control_layer",
                    triggered_at=now,
                    source="auto_risk",
                    cancelled_pending_orders=cancelled,
                    error_timestamps_utc=recent,
                )
                self._store.write(tripped)
            self._audit.append(
                DomainEvent(
                    event_type="kill_switch_triggered",
                    actor_id="control_layer",
                    actor_role=ActorRole.CONTROL_LAYER,
                    payload={
                        "rule_id": AutoTripRuleId.CONSECUTIVE_EXECUTION_ERRORS.value,
                        "reason": tripped.reason,
                        "cancelled_pending_orders": cancelled,
                        "holdings_sold": False,
                    },
                    severity="CRITICAL",
                )
            )
            return tripped
        return None

    def clear_error_streak(self) -> None:
        with self._lock:
            state = self.get_state()
            if state.armed or not state.error_timestamps_utc:
                return
            self._store.write(KillSwitchState(armed=False, source="normal", error_timestamps_utc=()))

    def reset(self, owner: AuthenticatedActor, note: str) -> KillSwitchState:
        now = self._clock.now_utc()
        try:
            ident = self._tokens.verify(owner, PermissionAction.RESET_KILL_SWITCH, now)
        except AuthenticationError as exc:
            self._audit.append(
                DomainEvent(
                    event_type="auth_denied",
                    actor_id=owner.identity.actor_id,
                    actor_role=owner.identity.role,
                    payload={"action": "reset_kill_switch", "error": str(exc)},
                    severity="CRITICAL",
                )
            )
            raise

        with self._lock:
            new_state = KillSwitchState(
                armed=False,
                source="normal",
                reset_at=now,
                reset_by=ident.actor_id,
            )
            self._store.write(new_state)

        self._audit.append(
            DomainEvent(
                event_type="kill_switch_reset",
                actor_id=ident.actor_id,
                actor_role=ident.role,
                payload={"note": note},
                severity="WARNING",
            )
        )
        return new_state
