"""Append-only SQLite audit log with SHA-256 hash chaining and DB-level tamper guards."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from trading_firm.models.schemas import ActorType


def _canonical_json(data: dict[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)


def _compute_hash(prev_hash: str, timestamp: str, actor: str, event_type: str, payload_json: str) -> str:
    raw = f"{prev_hash}|{timestamp}|{actor}|{event_type}|{payload_json}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class AuditLog:
    """Append-only ledger recording every instruction, tool call, approval, kill switch event, and order."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    run_id TEXT,
                    severity TEXT NOT NULL DEFAULT 'INFO',
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL
                )
                """
            )
            # Enforce append-only semantics inside SQLite itself
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS audit_events_no_update
                BEFORE UPDATE ON audit_events
                BEGIN
                    SELECT RAISE(ABORT, 'audit_events is append-only: UPDATE forbidden');
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS audit_events_no_delete
                BEFORE DELETE ON audit_events
                BEGIN
                    SELECT RAISE(ABORT, 'audit_events is append-only: DELETE forbidden');
                END
                """
            )

    def append(
        self,
        actor: ActorType | str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        run_id: str | None = None,
        severity: str = "INFO",
    ) -> dict[str, Any]:
        actor_str = actor.value if isinstance(actor, ActorType) else str(actor)
        ts = datetime.now(timezone.utc).isoformat()
        payload_json = _canonical_json(payload or {})

        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT entry_hash FROM audit_events ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            prev_hash = row["entry_hash"] if row else "GENESIS"
            entry_hash = _compute_hash(prev_hash, ts, actor_str, event_type, payload_json)
            cur = conn.execute(
                """
                INSERT INTO audit_events (timestamp, actor, event_type, run_id, severity, payload_json, prev_hash, entry_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (ts, actor_str, event_type, run_id, severity, payload_json, prev_hash, entry_hash),
            )
            seq = cur.lastrowid

        return {
            "seq": seq,
            "timestamp": ts,
            "actor": actor_str,
            "event_type": event_type,
            "run_id": run_id,
            "severity": severity,
            "payload": payload or {},
            "prev_hash": prev_hash,
            "entry_hash": entry_hash,
        }

    def list_events(
        self,
        *,
        limit: int = 100,
        event_type: str | None = None,
        run_id: str | None = None,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM audit_events WHERE 1=1"
        params: list[Any] = []
        if event_type:
            query += " AND event_type = ?"
            params.append(event_type)
        if run_id:
            query += " AND run_id = ?"
            params.append(run_id)
        query += " ORDER BY seq DESC LIMIT ?"
        params.append(limit)

        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()

        results: list[dict[str, Any]] = []
        for r in rows:
            results.append(
                {
                    "seq": r["seq"],
                    "timestamp": r["timestamp"],
                    "actor": r["actor"],
                    "event_type": r["event_type"],
                    "run_id": r["run_id"],
                    "severity": r["severity"],
                    "payload": json.loads(r["payload_json"]),
                    "prev_hash": r["prev_hash"],
                    "entry_hash": r["entry_hash"],
                }
            )
        return results

    def verify_integrity(self) -> tuple[bool, int, str]:
        """Recompute SHA-256 chain from genesis. Returns (ok, count, detail)."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM audit_events ORDER BY seq ASC").fetchall()

        expected_prev = "GENESIS"
        for r in rows:
            if r["prev_hash"] != expected_prev:
                return False, len(rows), f"Chain broken at seq={r['seq']}: prev_hash mismatch"
            computed = _compute_hash(
                r["prev_hash"], r["timestamp"], r["actor"], r["event_type"], r["payload_json"]
            )
            if computed != r["entry_hash"]:
                return False, len(rows), f"Tampered payload at seq={r['seq']}: entry_hash mismatch"
            expected_prev = r["entry_hash"]
        return True, len(rows), f"Verified {len(rows)} append-only audit entries"
