"""Audit log and external chain-anchor ports."""

from __future__ import annotations

from typing import Protocol

from trading_firm.domain.types import AuditEntry, ChainAnchor, DomainEvent, IntegrityReport


class AuditAnchorPort(Protocol):
    """External store holding signed chain heads to detect DB rollback, truncation, or full rewrite."""

    def publish(self, anchor: ChainAnchor) -> None: ...

    def latest(self) -> ChainAnchor | None: ...

    def all_anchors(self) -> list[ChainAnchor]: ...


class AuditLogPort(Protocol):
    def append(self, event: DomainEvent) -> AuditEntry: ...

    def list_events(self, *, limit: int = 100) -> list[AuditEntry]: ...

    def verify_integrity(self) -> IntegrityReport: ...
