"""Pure domain HoldoutGuard, HoldoutSplitConfig, and StrategyVersion sealing rules (D2).

Zero third-party imports, zero I/O, zero wall-clock calls.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Any


class HoldoutAccessViolationError(PermissionError):
    """Raised when research or in-sample tuning attempts to read holdout dates."""


class HoldoutAlreadyUsedError(RuntimeError):
    """Raised when the exact same strategy version attempts to evaluate a holdout twice."""


class HoldoutIntegrityError(RuntimeError):
    """Raised when a stored sealed holdout record fails checksum verification."""


class HoldoutStatus(StrEnum):
    SEALED_UNUSED = "SEALED_UNUSED"
    SEALED_USED = "SEALED_USED"
    BURNED_LINEAGE = "BURNED_LINEAGE"


def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)


def compute_checksum(data: Any) -> str:
    return hashlib.sha256(_canonical_json(data).encode("utf-8")).hexdigest()


def compute_code_hash_from_sources(named_sources: Iterable[tuple[str, bytes]]) -> str:
    """Compute deterministic SHA-256 hash over ordered ``(relative_name, content_bytes)`` pairs."""
    hasher = hashlib.sha256()
    for name, content in sorted(named_sources, key=lambda item: item[0]):
        hasher.update(name.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(content)
        hasher.update(b"\0")
    return hasher.hexdigest()


@dataclass(frozen=True)
class HoldoutSplitConfig:
    holdout_start: date
    config_hash: str


def build_holdout_split(holdout_start: date) -> HoldoutSplitConfig:
    digest = compute_checksum({"holdout_start": holdout_start.isoformat()})
    return HoldoutSplitConfig(holdout_start=holdout_start, config_hash=digest)


@dataclass(frozen=True)
class StrategyVersion:
    lineage_family_id: str
    code_hash: str
    params_hash: str
    data_snapshot_hash: str
    holdout_split_hash: str
    strategy_version_hash: str


def build_strategy_version(
    *,
    lineage_family_id: str,
    code_hash: str,
    params: dict[str, Any],
    data_snapshot_hash: str,
    holdout_split: HoldoutSplitConfig,
) -> StrategyVersion:
    params_hash = compute_checksum(params)
    version_hash = compute_checksum(
        {
            "code_hash": code_hash,
            "data_snapshot_hash": data_snapshot_hash,
            "holdout_split_hash": holdout_split.config_hash,
            "lineage_family_id": lineage_family_id,
            "params_hash": params_hash,
        }
    )
    return StrategyVersion(
        lineage_family_id=lineage_family_id,
        code_hash=code_hash,
        params_hash=params_hash,
        data_snapshot_hash=data_snapshot_hash,
        holdout_split_hash=holdout_split.config_hash,
        strategy_version_hash=version_hash,
    )


@dataclass(frozen=True)
class HoldoutRecord:
    strategy_version_hash: str
    lineage_family_id: str
    holdout_split_hash: str
    code_hash: str
    params_hash: str
    data_snapshot_hash: str
    evaluated_at: datetime
    status: HoldoutStatus
    contaminated: bool
    result: dict[str, Any]
    result_checksum: str


class HoldoutGuard:
    """Enforces that research and in-sample code paths physically cannot read holdout dates."""

    def __init__(self, split: HoldoutSplitConfig) -> None:
        self._split = split

    @property
    def split(self) -> HoldoutSplitConfig:
        return self._split

    def assert_in_sample_dates(self, dates: Iterable[str | date]) -> None:
        cutoff = self._split.holdout_start
        for raw in dates:
            d = raw if isinstance(raw, date) else date.fromisoformat(str(raw))
            if d >= cutoff:
                raise HoldoutAccessViolationError(
                    f"HoldoutGuard blocked access to holdout date {d.isoformat()} "
                    f"(in-sample ceiling is strictly before {cutoff.isoformat()})"
                )

    def in_sample_cutoff_iso(self) -> str:
        return self._split.holdout_start.isoformat()
