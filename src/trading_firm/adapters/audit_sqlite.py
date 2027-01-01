"""HMAC-SHA256 signed, append-only SQLite audit log with external chain-head anchoring."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from trading_firm.domain.types import AuditEntry, ChainAnchor, DomainEvent, IntegrityReport
from trading_firm.ports.audit import AuditAnchorPort
from trading_firm.ports.clock import ClockPort


def _canonical_json(data: dict[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)


def _hmac_hash(key: bytes, material: str) -> str:
    return hmac.new(key, material.encode("utf-8"), hashlib.sha256).hexdigest()


class SqliteAuditLog:
    """Append-only HMAC-signed audit log publishing every head hash to an external AuditAnchorPort."""

    def __init__(
        self,
        *,
        db_path: Path,
        signing_key: bytes,
        clock: ClockPort,
        anchor_port: AuditAnchorPort | None = None,
    ) -> None:
        if not signing_key:
            raise ValueError("audit signing_key must be non-empty")
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._key = signing_key
        self._clock = clock
        self._anchor = anchor_port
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
                CREATE TABLE IF NOT EXISTS signed_audit_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    schema_version TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    actor_role TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    run_id TEXT,
                    severity TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS signed_audit_no_update
                BEFORE UPDATE ON signed_audit_events
                BEGIN
                    SELECT RAISE(ABORT, 'signed_audit_events is append-only: UPDATE forbidden');
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS signed_audit_no_delete
                BEFORE DELETE ON signed_audit_events
                BEGIN
                    SELECT RAISE(ABORT, 'signed_audit_events is append-only: DELETE forbidden');
                END
                """
            )

    def _entry_material(
        self,
        *,
        prev_hash: str,
        schema_version: str,
        timestamp: str,
        actor_id: str,
        actor_role: str,
        event_type: str,
        payload_json: str,
    ) -> str:
        return f"{prev_hash}|{schema_version}|{timestamp}|{actor_id}|{actor_role}|{event_type}|{payload_json}"

    def _anchor_sig(self, seq: int, entry_hash: str, anchored_at: str) -> str:
        return _hmac_hash(self._key, f"ANCHOR|{seq}|{entry_hash}|{anchored_at}")

    def append_on_connection(
        self, conn: sqlite3.Connection, event: DomainEvent
    ) -> tuple[AuditEntry, ChainAnchor | None]:
        """Insert an HMAC-signed audit row inside the caller's open SQLite transaction.

        Does NOT commit and does NOT publish the external anchor; callers MUST publish
        the returned anchor strictly after ``COMMIT`` succeeds via ``publish_anchor()``.
        """
        ts = self._clock.now_utc().isoformat()
        payload_json = _canonical_json(event.payload)
        row = conn.execute(
            "SELECT entry_hash FROM signed_audit_events ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        prev_hash = str(row[0]) if row else "GENESIS"
        entry_hash = _hmac_hash(
            self._key,
            self._entry_material(
                prev_hash=prev_hash,
                schema_version=event.schema_version,
                timestamp=ts,
                actor_id=event.actor_id,
                actor_role=event.actor_role.value,
                event_type=event.event_type,
                payload_json=payload_json,
            ),
        )
        cur = conn.execute(
            """
            INSERT INTO signed_audit_events (
                schema_version, timestamp, actor_id, actor_role, event_type,
                run_id, severity, payload_json, prev_hash, entry_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.schema_version,
                ts,
                event.actor_id,
                event.actor_role.value,
                event.event_type,
                event.run_id,
                event.severity,
                payload_json,
                prev_hash,
                entry_hash,
            ),
        )
        seq = int(cur.lastrowid or 0)
        anchor = (
            ChainAnchor(
                seq=seq,
                entry_hash=entry_hash,
                anchor_signature=self._anchor_sig(seq, entry_hash, ts),
                anchored_at=ts,
            )
            if self._anchor is not None
            else None
        )
        entry = AuditEntry(
            seq=seq,
            schema_version=event.schema_version,
            timestamp=ts,
            actor_id=event.actor_id,
            actor_role=event.actor_role.value,
            event_type=event.event_type,
            run_id=event.run_id,
            severity=event.severity,
            payload=event.payload,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )
        return entry, anchor

    def publish_anchor(self, anchor: ChainAnchor | None) -> None:
        """Publish a previously computed anchor head after its SQLite transaction commits."""
        if self._anchor is not None and anchor is not None:
            self._anchor.publish(anchor)

    def ensure_anchor_synced(self) -> ChainAnchor | None:
        """Repair external anchor lag if a prior crash occurred between COMMIT and publish_anchor()."""
        if self._anchor is None:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT seq, entry_hash, timestamp FROM signed_audit_events ORDER BY seq DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        latest_db_seq = int(row["seq"])
        latest_anchor = self._anchor.latest()
        if latest_anchor is not None and latest_anchor.seq >= latest_db_seq:
            return latest_anchor
        entry_hash = str(row["entry_hash"])
        ts = str(row["timestamp"])
        anchor = ChainAnchor(
            seq=latest_db_seq,
            entry_hash=entry_hash,
            anchor_signature=self._anchor_sig(latest_db_seq, entry_hash, ts),
            anchored_at=ts,
        )
        self._anchor.publish(anchor)
        return anchor

    def append(self, event: DomainEvent) -> AuditEntry:
        with self._lock, self._connect() as conn:
            entry, anchor = self.append_on_connection(conn, event)
        self.publish_anchor(anchor)
        return entry

    def list_events(self, *, limit: int = 100) -> list[AuditEntry]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM signed_audit_events ORDER BY seq DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            AuditEntry(
                seq=int(r["seq"]),
                schema_version=str(r["schema_version"]),
                timestamp=str(r["timestamp"]),
                actor_id=str(r["actor_id"]),
                actor_role=str(r["actor_role"]),
                event_type=str(r["event_type"]),
                run_id=r["run_id"],
                severity=str(r["severity"]),
                payload=json.loads(r["payload_json"]),
                prev_hash=str(r["prev_hash"]),
                entry_hash=str(r["entry_hash"]),
            )
            for r in rows
        ]

    def verify_integrity(self) -> IntegrityReport:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM signed_audit_events ORDER BY seq ASC").fetchall()

        expected_prev = "GENESIS"
        by_seq: dict[int, str] = {}
        for r in rows:
            seq = int(r["seq"])
            if str(r["prev_hash"]) != expected_prev:
                return IntegrityReport(False, len(rows), None, f"Chain broken at seq={seq}: prev_hash mismatch")
            computed = _hmac_hash(
                self._key,
                self._entry_material(
                    prev_hash=str(r["prev_hash"]),
                    schema_version=str(r["schema_version"]),
                    timestamp=str(r["timestamp"]),
                    actor_id=str(r["actor_id"]),
                    actor_role=str(r["actor_role"]),
                    event_type=str(r["event_type"]),
                    payload_json=str(r["payload_json"]),
                ),
            )
            if not hmac.compare_digest(computed, str(r["entry_hash"])):
                return IntegrityReport(False, len(rows), None, f"Signature mismatch at seq={seq}")
            expected_prev = str(r["entry_hash"])
            by_seq[seq] = expected_prev

        anchored_seq: int | None = None
        if self._anchor is not None:
            latest = self._anchor.latest()
            if latest is not None:
                anchored_seq = latest.seq
                expected_asig = self._anchor_sig(latest.seq, latest.entry_hash, latest.anchored_at)
                if not hmac.compare_digest(latest.anchor_signature, expected_asig):
                    return IntegrityReport(False, len(rows), anchored_seq, "External anchor signature invalid")
                if latest.seq not in by_seq:
                    return IntegrityReport(
                        False,
                        len(rows),
                        anchored_seq,
                        f"Audit log truncated/rewritten: anchor seq={latest.seq} missing from DB",
                    )
                if not hmac.compare_digest(by_seq[latest.seq], latest.entry_hash):
                    return IntegrityReport(
                        False,
                        len(rows),
                        anchored_seq,
                        f"Audit log rewritten: DB hash at seq={latest.seq} disagrees with external anchor",
                    )

        return IntegrityReport(
            True,
            len(rows),
            anchored_seq,
            f"Verified {len(rows)} HMAC-signed entries"
            + (f" anchored at seq={anchored_seq}" if anchored_seq is not None else ""),
        )
