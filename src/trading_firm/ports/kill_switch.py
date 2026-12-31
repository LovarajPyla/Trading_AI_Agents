"""Split KillSwitch interfaces (ISP): Reader, Trigger, Reset, and backing Store port."""

from __future__ import annotations

from typing import Protocol

from trading_firm.domain.types import AuthenticatedActor, KillSwitchState


class KillSwitchStorePort(Protocol):
    def read(self) -> KillSwitchState: ...

    def write(self, state: KillSwitchState) -> None: ...


class KillSwitchReader(Protocol):
    def get_state(self) -> KillSwitchState: ...

    def is_armed(self) -> bool: ...

    def ensure_disarmed(self, context: str) -> None: ...


class KillSwitchTrigger(Protocol):
    def trigger(
        self,
        actor: AuthenticatedActor,
        reason: str,
        *,
        source: str = "auto_risk",
        run_id: str | None = None,
    ) -> KillSwitchState: ...

    def record_execution_error(self, error_detail: str) -> KillSwitchState | None: ...

    def clear_error_streak(self) -> None: ...


class KillSwitchReset(Protocol):
    """Held exclusively by the Owner composition root — never injected into agents or OrderGate."""

    def reset(self, owner: AuthenticatedActor, note: str) -> KillSwitchState: ...
