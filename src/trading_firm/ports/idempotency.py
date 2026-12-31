"""Idempotency and single-use approval consumption store ports."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol


class IdempotencyStorePort(Protocol):
    def exists(self, key: str) -> bool: ...

    def try_claim(self, key: str, order_id: str, claimed_at: datetime) -> bool: ...

    def mark_executed(self, key: str, fill_id: str, executed_at: datetime) -> None: ...

    def release(self, key: str) -> None: ...


class UsedApprovalStorePort(Protocol):
    def is_used(self, approval_id: str) -> bool: ...

    def try_consume(
        self,
        approval_id: str,
        order_digest: str,
        consumed_at: datetime,
    ) -> bool: ...
