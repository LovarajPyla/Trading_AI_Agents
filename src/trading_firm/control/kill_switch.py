"""Persistent, fail-closed Owner Kill Switch sitting ABOVE the CEO agent.

Rules (PDF Part 2 & Part 4):
- Order gate checks it before EVERY order.
- Fail-closed: if the switch state cannot be read or is corrupted, it behaves as ARMED.
- Pressing it blocks new orders, cancels pending orders, and stops agent runs.
- It does NOT sell existing holdings; closing all positions is a separate Owner-confirmed action.
- Owner, CEO, dept agents (stopping own work), and Control Layer may TRIGGER it.
- ONLY the Owner may RESET it.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from trading_firm.control.audit_log import AuditLog
from trading_firm.models.permissions import PermissionAction, require_permission
from trading_firm.models.schemas import ActorType, KillSwitchState


class KillSwitchTrippedError(RuntimeError):
    """Raised whenever an agent or order attempts to proceed while the kill switch is armed."""


class KillSwitch:
    def __init__(
        self,
        state_path: Path,
        audit_log: AuditLog,
        *,
        on_trigger_cancel_pending: Callable[[str], int] | None = None,
    ) -> None:
        self.state_path = Path(state_path)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.audit_log = audit_log
        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._on_trigger_cancel_pending = on_trigger_cancel_pending

        if not self.state_path.exists():
            self._write_state(KillSwitchState(armed=False, source="normal"))
        else:
            st = self.get_state()
            if st.armed:
                self._cancel_event.set()

    def set_cancel_pending_callback(self, cb: Callable[[str], int]) -> None:
        self._on_trigger_cancel_pending = cb

    def _write_state(self, state: KillSwitchState) -> None:
        import os

        tmp = self.state_path.with_suffix(".tmp")
        if tmp.exists() or tmp.is_symlink():
            tmp.unlink()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(tmp), flags, 0o600)
        try:
            os.write(fd, state.model_dump_json(indent=2).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        tmp.replace(self.state_path)
        os.chmod(self.state_path, 0o600)

    def get_state(self) -> KillSwitchState:
        """Read switch state from disk. Fail-closed on ANY error or corruption."""
        try:
            if not self.state_path.exists():
                return KillSwitchState(
                    armed=True,
                    reason="Kill switch state file missing — failing closed",
                    triggered_by="system",
                    triggered_at=datetime.now(timezone.utc),
                    source="fail_closed",
                )
            raw = self.state_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict) or "armed" not in data:
                raise ValueError("Invalid kill switch JSON schema")
            return KillSwitchState.model_validate(data)
        except Exception as exc:  # noqa: BLE001 — intentionally fail-closed on any read error
            return KillSwitchState(
                armed=True,
                reason=f"Kill switch unreadable ({exc}) — failing closed",
                triggered_by="system",
                triggered_at=datetime.now(timezone.utc),
                source="fail_closed",
            )

    def is_armed(self) -> bool:
        return self.get_state().armed or self._cancel_event.is_set()

    def ensure_disarmed(self, context: str = "operation") -> None:
        state = self.get_state()
        if state.armed or self._cancel_event.is_set():
            raise KillSwitchTrippedError(
                f"Blocked {context}: KILL SWITCH IS ARMED ({state.reason or 'armed'})"
            )

    def trigger(
        self,
        actor: ActorType,
        reason: str,
        *,
        source: str = "manual_owner",
        run_id: str | None = None,
    ) -> KillSwitchState:
        try:
            require_permission(actor, PermissionAction.TRIGGER_KILL_SWITCH)
        except PermissionError as exc:
            self.audit_log.append(
                actor,
                "permission_denied",
                {"action": "trigger_kill_switch", "reason": str(exc)},
                run_id=run_id,
                severity="CRITICAL",
            )
            raise

        with self._lock:
            self._cancel_event.set()
            cancelled = 0
            if self._on_trigger_cancel_pending is not None:
                try:
                    cancelled = int(self._on_trigger_cancel_pending(reason))
                except Exception as exc:  # noqa: BLE001
                    self.audit_log.append(
                        ActorType.CONTROL_LAYER,
                        "kill_switch_cancel_pending_error",
                        {"error": str(exc)},
                        run_id=run_id,
                        severity="ERROR",
                    )

            current = self.get_state()
            new_state = KillSwitchState(
                armed=True,
                reason=reason,
                triggered_by=actor.value,
                triggered_at=datetime.now(timezone.utc),
                source=source,
                cancelled_pending_orders=cancelled,
                error_streak=current.error_streak if current.source != "fail_closed" else 0,
            )
            self._write_state(new_state)

        self.audit_log.append(
            actor,
            "kill_switch_triggered",
            {
                "reason": reason,
                "source": source,
                "cancelled_pending_orders": cancelled,
                "holdings_sold": False,  # Never auto-sell holdings
            },
            run_id=run_id,
            severity="CRITICAL",
        )
        return new_state

    def record_execution_error(self, error_detail: str, threshold: int = 3) -> KillSwitchState | None:
        """Increment consecutive error streak; auto-trip kill switch if threshold is hit."""
        with self._lock:
            state = self.get_state()
            if state.armed:
                return state
            state.error_streak += 1
            streak = state.error_streak
            self._write_state(state)

        self.audit_log.append(
            ActorType.CONTROL_LAYER,
            "execution_error_recorded",
            {"error": error_detail, "error_streak": streak, "threshold": threshold},
            severity="WARNING",
        )
        if streak >= threshold:
            return self.trigger(
                ActorType.CONTROL_LAYER,
                f"Auto-tripped after {streak} consecutive errors: {error_detail}",
                source="auto_risk",
            )
        return None

    def clear_error_streak(self) -> None:
        with self._lock:
            state = self.get_state()
            if state.source == "fail_closed" or state.error_streak == 0:
                return
            state.error_streak = 0
            self._write_state(state)

    def reset(self, actor: ActorType, note: str = "Owner verified system safe") -> KillSwitchState:
        """ONLY the Owner may reset the kill switch."""
        try:
            require_permission(actor, PermissionAction.RESET_KILL_SWITCH)
        except PermissionError as exc:
            self.audit_log.append(
                actor,
                "permission_denied",
                {"action": "reset_kill_switch", "error": str(exc)},
                severity="CRITICAL",
            )
            raise

        with self._lock:
            new_state = KillSwitchState(
                armed=False,
                reason="",
                triggered_by="",
                triggered_at=None,
                source="normal",
                cancelled_pending_orders=0,
                error_streak=0,
                reset_at=datetime.now(timezone.utc),
                reset_by=actor.value,
            )
            self._write_state(new_state)
            self._cancel_event.clear()

        self.audit_log.append(
            actor,
            "kill_switch_reset",
            {"note": note},
            severity="WARNING",
        )
        return new_state
