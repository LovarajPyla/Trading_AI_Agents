"""Idempotency, single-use approval consumption, and atomic claim ports."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol


class IdempotencyStorePort(Protocol):
    def exists(self, key: str) -> bool: ...

    def try_claim(self, key: str, order_id: str, claimed_at: datetime) -> bool: ...

    def mark_in_flight(self, key: str, at: datetime) -> None: ...

    def mark_executed(self, key: str, fill_id: str, executed_at: datetime) -> None: ...

    def mark_unknown(self, key: str) -> None: ...

    def mark_confirmed_rejected(self, key: str, reason: str, at: datetime) -> None: ...

    def mark_confirmed_not_submitted(self, key: str, reason: str, at: datetime) -> None: ...

    def mark_owner_override_not_filled(
        self,
        key: str,
        *,
        evidence_ref: str,
        evidence_hash: str,
        resolved_by: str,
        reason: str,
        at: datetime,
        evidence_content: str = "",
    ) -> None: ...

    def mark_owner_override_with_audit(
        self,
        key: str,
        *,
        evidence_ref: str,
        evidence_hash: str,
        evidence_content: str,
        resolved_by: str,
        reason: str,
        at: datetime,
        audit_log: Any,
        audit_event: Any,
    ) -> None: ...

    def get_record(self, key: str) -> dict[str, str] | None: ...

    def release(self, key: str) -> None: ...

    def list_unresolved(self) -> list[tuple[str, str, str]]: ...


class UsedApprovalStorePort(Protocol):
    def is_used(self, approval_id: str) -> bool: ...

    def try_consume(
        self,
        approval_id: str,
        order_digest: str,
        consumed_at: datetime,
    ) -> bool: ...


class AtomicOrderClaimPort(Protocol):
    """Atomically claims an idempotency key AND consumes an approval_id in ONE transaction."""

    def claim_and_consume(
        self,
        *,
        idempotency_key: str,
        order_id: str,
        approval_id: str | None,
        order_digest: str | None,
        now: datetime,
    ) -> tuple[bool, str]: ...
