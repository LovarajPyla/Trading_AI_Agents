"""SQLite HoldoutRegistryPort adapter sealing single-use holdout evaluations with checksum & audit."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from trading_firm.domain.holdout import (
    HoldoutAlreadyUsedError,
    HoldoutIntegrityError,
    HoldoutRecord,
    HoldoutStatus,
    StrategyVersion,
    compute_checksum,
)
from trading_firm.domain.types import ActorRole, DomainEvent
from trading_firm.ports.audit import AuditLogPort
from trading_firm.ports.clock import ClockPort


class SqliteHoldoutRegistry:
    """Persistent registry guaranteeing exact-once holdout evaluation and contamination tracking."""

    def __init__(self, *, db_path: Path, clock: ClockPort) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS holdout_evaluations (
                    strategy_version_hash TEXT PRIMARY KEY,
                    lineage_family_id TEXT NOT NULL,
                    holdout_split_hash TEXT NOT NULL,
                    code_hash TEXT NOT NULL,
                    params_hash TEXT NOT NULL,
                    data_snapshot_hash TEXT NOT NULL,
                    evaluated_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    contaminated INTEGER NOT NULL,
                    result_json TEXT NOT NULL,
                    result_checksum TEXT NOT NULL
                )
                """
            )

    def _row_to_record(self, row: sqlite3.Row) -> HoldoutRecord:
        result_raw = str(row["result_json"])
        result_obj: dict[str, Any] = json.loads(result_raw)
        stored_checksum = str(row["result_checksum"])
        recomputed = compute_checksum(result_obj)
        if stored_checksum != recomputed:
            raise HoldoutIntegrityError(
                f"Holdout record '{row['strategy_version_hash']}' failed checksum integrity verification"
            )
        return HoldoutRecord(
            strategy_version_hash=str(row["strategy_version_hash"]),
            lineage_family_id=str(row["lineage_family_id"]),
            holdout_split_hash=str(row["holdout_split_hash"]),
            code_hash=str(row["code_hash"]),
            params_hash=str(row["params_hash"]),
            data_snapshot_hash=str(row["data_snapshot_hash"]),
            evaluated_at=datetime.fromisoformat(str(row["evaluated_at"])),
            status=HoldoutStatus(str(row["status"])),
            contaminated=bool(row["contaminated"]),
            result=result_obj,
            result_checksum=stored_checksum,
        )

    def get_evaluation(self, strategy_version_hash: str) -> HoldoutRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM holdout_evaluations WHERE strategy_version_hash = ?",
                (strategy_version_hash,),
            ).fetchone()
        return self._row_to_record(row) if row else None

    def latest_for_lineage(
        self, lineage_family_id: str, holdout_split_hash: str
    ) -> HoldoutRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM holdout_evaluations
                WHERE lineage_family_id = ? AND holdout_split_hash = ?
                ORDER BY evaluated_at DESC, rowid DESC LIMIT 1
                """,
                (lineage_family_id, holdout_split_hash),
            ).fetchone()
        return self._row_to_record(row) if row else None

    def lineage_status(self, lineage_family_id: str, holdout_split_hash: str) -> HoldoutStatus:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT status, contaminated FROM holdout_evaluations
                WHERE lineage_family_id = ? AND holdout_split_hash = ?
                """,
                (lineage_family_id, holdout_split_hash),
            ).fetchall()
        if not rows:
            return HoldoutStatus.SEALED_UNUSED
        if any(bool(r["contaminated"]) or r["status"] == HoldoutStatus.BURNED_LINEAGE.value for r in rows):
            return HoldoutStatus.BURNED_LINEAGE
        return HoldoutStatus.SEALED_USED

    def record_evaluation(
        self,
        version: StrategyVersion,
        result: dict[str, Any],
        *,
        audit_log: AuditLogPort | None = None,
    ) -> HoldoutRecord:
        now = self._clock.now_utc()
        result_json = json.dumps(result, sort_keys=True, separators=(",", ":"), default=str)
        result_checksum = compute_checksum(json.loads(result_json))

        with self._lock, self._connect() as conn:
            existing_exact = conn.execute(
                "SELECT evaluated_at FROM holdout_evaluations WHERE strategy_version_hash = ?",
                (version.strategy_version_hash,),
            ).fetchone()
            if existing_exact is not None:
                raise HoldoutAlreadyUsedError(
                    f"Holdout already evaluated for strategy version '{version.strategy_version_hash}' "
                    f"on {existing_exact['evaluated_at']}; single-use rule forbids re-running."
                )

            prior_lineage = conn.execute(
                """
                SELECT COUNT(*) AS c FROM holdout_evaluations
                WHERE lineage_family_id = ? AND holdout_split_hash = ?
                """,
                (version.lineage_family_id, version.holdout_split_hash),
            ).fetchone()
            prior_count = int(prior_lineage["c"]) if prior_lineage else 0
            contaminated = prior_count > 0
            status = HoldoutStatus.BURNED_LINEAGE if contaminated else HoldoutStatus.SEALED_USED

            conn.execute(
                """
                INSERT INTO holdout_evaluations (
                    strategy_version_hash, lineage_family_id, holdout_split_hash,
                    code_hash, params_hash, data_snapshot_hash,
                    evaluated_at, status, contaminated, result_json, result_checksum
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    version.strategy_version_hash,
                    version.lineage_family_id,
                    version.holdout_split_hash,
                    version.code_hash,
                    version.params_hash,
                    version.data_snapshot_hash,
                    now.isoformat(),
                    status.value,
                    1 if contaminated else 0,
                    result_json,
                    result_checksum,
                ),
            )

        if audit_log is not None:
            audit_log.append(
                DomainEvent(
                    event_type="holdout_burned_lineage" if contaminated else "holdout_evaluated_once",
                    actor_id="backtest_dept",
                    actor_role=ActorRole.BACKTEST_DEPT,
                    payload={
                        "lineage_family_id": version.lineage_family_id,
                        "strategy_version_hash": version.strategy_version_hash,
                        "holdout_split_hash": version.holdout_split_hash,
                        "params_hash": version.params_hash,
                        "data_snapshot_hash": version.data_snapshot_hash,
                        "result_checksum": result_checksum,
                        "status": status.value,
                        "contaminated": contaminated,
                    },
                    severity="WARNING" if contaminated else "INFO",
                )
            )

        return HoldoutRecord(
            strategy_version_hash=version.strategy_version_hash,
            lineage_family_id=version.lineage_family_id,
            holdout_split_hash=version.holdout_split_hash,
            code_hash=version.code_hash,
            params_hash=version.params_hash,
            data_snapshot_hash=version.data_snapshot_hash,
            evaluated_at=now,
            status=status,
            contaminated=contaminated,
            result=json.loads(result_json),
            result_checksum=result_checksum,
        )
