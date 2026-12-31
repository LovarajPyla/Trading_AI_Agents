"""HoldoutRegistryPort persisting sealed single-use holdout evaluations."""

from __future__ import annotations

from typing import Any, Protocol

from trading_firm.domain.holdout import HoldoutRecord, HoldoutStatus, StrategyVersion
from trading_firm.ports.audit import AuditLogPort


class HoldoutRegistryPort(Protocol):
    def record_evaluation(
        self,
        version: StrategyVersion,
        result: dict[str, Any],
        *,
        audit_log: AuditLogPort | None = None,
    ) -> HoldoutRecord: ...

    def get_evaluation(self, strategy_version_hash: str) -> HoldoutRecord | None: ...

    def latest_for_lineage(self, lineage_family_id: str, holdout_split_hash: str) -> HoldoutRecord | None: ...

    def lineage_status(self, lineage_family_id: str, holdout_split_hash: str) -> HoldoutStatus: ...
