"""Budget enforcement for steps, wall-clock seconds, tokens, and daily USD spend (PDF Part 4)."""

from __future__ import annotations

import threading

from trading_firm.adapters.clock import SystemClock
from trading_firm.config import GovernanceConfig
from trading_firm.domain.types import ActorRole, DomainEvent
from trading_firm.ports.audit import AuditLogPort
from trading_firm.ports.clock import ClockPort


class BudgetExceededError(RuntimeError):
    """Raised when an agent or the firm exceeds its configured step, time, token, or spend cap."""


class BudgetTracker:
    def __init__(
        self,
        config: GovernanceConfig,
        audit_log: AuditLogPort,
        *,
        clock: ClockPort | None = None,
    ) -> None:
        self.config = config
        self.audit_log = audit_log
        self._clock: ClockPort = clock or SystemClock()
        self._lock = threading.Lock()
        self._day = self._clock.now_utc().date().isoformat()
        self._daily_spend_usd = 0.0
        self._daily_tokens = 0

    def _roll_day_if_needed(self) -> None:
        today = self._clock.now_utc().date().isoformat()
        if today != self._day:
            self._day = today
            self._daily_spend_usd = 0.0
            self._daily_tokens = 0

    def check_daily_cap(self, run_id: str | None = None) -> None:
        with self._lock:
            self._roll_day_if_needed()
            if self._daily_spend_usd >= self.config.daily_llm_spend_cap_usd:
                self.audit_log.append(
                    DomainEvent(
                        event_type="budget_exceeded",
                        actor_id=ActorRole.CONTROL_LAYER.value,
                        actor_role=ActorRole.CONTROL_LAYER,
                        payload={
                            "scope": "daily_spend_usd",
                            "spent": round(self._daily_spend_usd, 6),
                            "cap": self.config.daily_llm_spend_cap_usd,
                        },
                        run_id=run_id,
                        severity="WARNING",
                    )
                )
                raise BudgetExceededError(
                    f"Daily LLM spend cap reached: ${self._daily_spend_usd:.4f} >= ${self.config.daily_llm_spend_cap_usd:.2f}"
                )

    def record_usage(
        self,
        *,
        role: str,
        tokens_in: int,
        tokens_out: int,
        cost_usd: float,
        steps: int = 1,
        started_at_monotonic: float | None = None,
        run_id: str | None = None,
    ) -> None:
        total_tokens = max(0, tokens_in) + max(0, tokens_out)
        if steps > self.config.max_steps_per_agent:
            raise BudgetExceededError(
                f"Role '{role}' exceeded max steps ({steps} > {self.config.max_steps_per_agent})"
            )
        if total_tokens > self.config.max_tokens_per_agent:
            raise BudgetExceededError(
                f"Role '{role}' exceeded max tokens ({total_tokens} > {self.config.max_tokens_per_agent})"
            )
        if started_at_monotonic is not None:
            elapsed = self._clock.monotonic() - started_at_monotonic
            if elapsed > self.config.max_seconds_per_agent:
                raise BudgetExceededError(
                    f"Role '{role}' exceeded time limit ({elapsed:.1f}s > {self.config.max_seconds_per_agent}s)"
                )

        with self._lock:
            self._roll_day_if_needed()
            self._daily_spend_usd += max(0.0, cost_usd)
            self._daily_tokens += total_tokens

    def snapshot(self) -> dict[str, float | int | str]:
        with self._lock:
            self._roll_day_if_needed()
            return {
                "day": self._day,
                "daily_spend_usd": round(self._daily_spend_usd, 6),
                "daily_spend_cap_usd": self.config.daily_llm_spend_cap_usd,
                "daily_tokens": self._daily_tokens,
                "max_tokens_per_agent": self.config.max_tokens_per_agent,
                "max_steps_per_agent": self.config.max_steps_per_agent,
                "max_seconds_per_agent": self.config.max_seconds_per_agent,
            }
