"""Persistent SQLite idempotency & single-use approval stores with atomic cross-table claims."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from trading_firm.adapters.audit_sqlite import SqliteAuditLog
from trading_firm.domain.types import ActorRole, DomainEvent, IdempotencyTransitionError

TERMINAL_IDEMPOTENCY_STATES: frozenset[str] = frozenset(
    {
        "EXECUTED",
        "CONFIRMED_REJECTED",
        "CONFIRMED_NOT_SUBMITTED",
        "OWNER_OVERRIDDEN_NOT_FILLED",
    }
)


class SqliteIdempotencyStore:
    """Default persistent idempotency + used-approval coordinator shared across restarts.

    All state mutations execute conditional compare-and-swap (CAS) SQLite updates
    requiring ``rowcount == 1`` so terminal states (``EXECUTED``, ``CONFIRMED_REJECTED``,
    ``CONFIRMED_NOT_SUBMITTED``, ``OWNER_OVERRIDDEN_NOT_FILLED``) can NEVER be overwritten.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS order_idempotency (
                    idempotency_key TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    fill_id TEXT,
                    claimed_at TEXT NOT NULL,
                    executed_at TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS used_approvals (
                    approval_id TEXT PRIMARY KEY,
                    order_digest TEXT NOT NULL,
                    consumed_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_outbox (
                    outbox_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL,
                    event_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    flushed_at TEXT
                )
                """
            )
            cols = {
                str(r[1]) for r in conn.execute("PRAGMA table_info(order_idempotency)").fetchall()
            }
            for col in (
                "approval_id",
                "updated_at",
                "last_error",
                "broker_status",
                "resolution_kind",
                "evidence_ref",
                "evidence_hash",
                "evidence_content",
                "resolved_by",
                "resolved_at",
            ):
                if col not in cols:
                    conn.execute(
                        f"ALTER TABLE order_idempotency ADD COLUMN {col} TEXT NOT NULL DEFAULT ''"
                    )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def exists(self, key: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM order_idempotency WHERE idempotency_key = ?", (key,)
            ).fetchone()
        return row is not None

    def try_claim(self, key: str, order_id: str, claimed_at: datetime) -> bool:
        ts = claimed_at.isoformat()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO order_idempotency (idempotency_key, order_id, status, claimed_at, updated_at)
                VALUES (?, ?, 'CLAIMED', ?, ?)
                """,
                (key, order_id, ts, ts),
            )
            return (cur.rowcount or 0) == 1

    def claim_and_consume(
        self,
        *,
        idempotency_key: str,
        order_id: str,
        approval_id: str | None,
        order_digest: str | None,
        now: datetime,
    ) -> tuple[bool, str]:
        """Claim idempotency_key AND consume approval_id inside ONE BEGIN IMMEDIATE transaction."""
        ts = now.isoformat()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur_idem = conn.execute(
                    """
                    INSERT OR IGNORE INTO order_idempotency (
                        idempotency_key, order_id, status, claimed_at, approval_id, updated_at
                    ) VALUES (?, ?, 'CLAIMED', ?, ?, ?)
                    """,
                    (idempotency_key, order_id, ts, approval_id or "", ts),
                )
                if (cur_idem.rowcount or 0) != 1:
                    conn.execute("ROLLBACK")
                    return False, "duplicate_idempotency_key"
                if approval_id is not None and order_digest is not None:
                    cur_apr = conn.execute(
                        """
                        INSERT OR IGNORE INTO used_approvals (approval_id, order_digest, consumed_at)
                        VALUES (?, ?, ?)
                        """,
                        (approval_id, order_digest, ts),
                    )
                    if (cur_apr.rowcount or 0) != 1:
                        conn.execute("ROLLBACK")
                        return False, "approval_already_used"
                conn.execute("COMMIT")
                return True, ""
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def mark_in_flight(self, key: str, at: datetime) -> None:
        """Transition CLAIMED -> IN_FLIGHT strictly via CAS (rowcount == 1)."""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE order_idempotency
                SET status = 'IN_FLIGHT', updated_at = ?
                WHERE idempotency_key = ? AND status = 'CLAIMED'
                """,
                (at.isoformat(), key),
            )
            if (cur.rowcount or 0) != 1:
                raise IdempotencyTransitionError(
                    f"Cannot mark '{key}' IN_FLIGHT: expected status CLAIMED"
                )

    def mark_executed(self, key: str, fill_id: str, executed_at: datetime) -> None:
        """Transition non-terminal state -> EXECUTED strictly via CAS (rowcount == 1)."""
        ts = executed_at.isoformat()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE order_idempotency
                SET status = 'EXECUTED', fill_id = ?, executed_at = ?, updated_at = ?, broker_status = 'FILLED'
                WHERE idempotency_key = ?
                  AND status IN ('CLAIMED', 'IN_FLIGHT', 'UNKNOWN', 'UNKNOWN_EXECUTION')
                """,
                (fill_id, ts, ts, key),
            )
            if (cur.rowcount or 0) != 1:
                raise IdempotencyTransitionError(
                    f"Cannot mark '{key}' EXECUTED: missing or already in a terminal state"
                )

    def mark_unknown(self, key: str) -> None:
        """Transition non-terminal state -> UNKNOWN_EXECUTION strictly via CAS (rowcount == 1)."""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE order_idempotency
                SET status = 'UNKNOWN_EXECUTION'
                WHERE idempotency_key = ?
                  AND status IN ('CLAIMED', 'IN_FLIGHT', 'UNKNOWN', 'UNKNOWN_EXECUTION')
                """,
                (key,),
            )
            if (cur.rowcount or 0) != 1:
                raise IdempotencyTransitionError(
                    f"Cannot mark '{key}' UNKNOWN_EXECUTION: missing or already in a terminal state"
                )

    def mark_confirmed_rejected(self, key: str, reason: str, at: datetime) -> None:
        """Transition non-terminal state -> CONFIRMED_REJECTED strictly via CAS (rowcount == 1)."""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE order_idempotency
                SET status = 'CONFIRMED_REJECTED', last_error = ?, broker_status = 'REJECTED', updated_at = ?
                WHERE idempotency_key = ?
                  AND status IN ('CLAIMED', 'IN_FLIGHT', 'UNKNOWN', 'UNKNOWN_EXECUTION')
                """,
                (reason, at.isoformat(), key),
            )
            if (cur.rowcount or 0) != 1:
                raise IdempotencyTransitionError(
                    f"Cannot mark '{key}' CONFIRMED_REJECTED: missing or already in a terminal state"
                )

    def mark_confirmed_not_submitted(self, key: str, reason: str, at: datetime) -> None:
        """Mark ONLY pre-submission CLAIMED rows as CONFIRMED_NOT_SUBMITTED.

        Never call on IN_FLIGHT or UNKNOWN_EXECUTION rows (use mark_owner_override_with_audit).
        """
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE order_idempotency
                SET status = 'CONFIRMED_NOT_SUBMITTED',
                    resolution_kind = 'PRE_SUBMIT_ABORT',
                    last_error = ?,
                    broker_status = 'NOT_FOUND',
                    updated_at = ?
                WHERE idempotency_key = ? AND status = 'CLAIMED'
                """,
                (reason, at.isoformat(), key),
            )
            if (cur.rowcount or 0) != 1:
                raise IdempotencyTransitionError(
                    f"mark_confirmed_not_submitted('{key}') is permitted ONLY when status is CLAIMED"
                )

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
    ) -> None:
        """Record an explicit OWNER_OVERRIDE without falsifying broker_status as NOT_FOUND."""
        ts = at.isoformat()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE order_idempotency
                SET status = 'OWNER_OVERRIDDEN_NOT_FILLED',
                    resolution_kind = 'OWNER_OVERRIDE',
                    evidence_ref = ?,
                    evidence_hash = ?,
                    evidence_content = ?,
                    resolved_by = ?,
                    resolved_at = ?,
                    last_error = ?,
                    updated_at = ?
                WHERE idempotency_key = ?
                  AND status IN ('UNKNOWN', 'UNKNOWN_EXECUTION', 'IN_FLIGHT')
                """,
                (evidence_ref, evidence_hash, evidence_content, resolved_by, ts, reason, ts, key),
            )
            if (cur.rowcount or 0) != 1:
                raise IdempotencyTransitionError(
                    f"Cannot owner-override idempotency key '{key}': not in an unresolved post-submission state"
                )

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
        audit_event: DomainEvent,
    ) -> None:
        """Persist OWNER_OVERRIDE and its signed audit event atomically.

        - When ``audit_log`` is a ``SqliteAuditLog`` sharing this DB file: updates
          ``order_idempotency`` and inserts into ``signed_audit_events`` in ONE
          ``BEGIN IMMEDIATE`` transaction, publishing the external anchor strictly
          after ``COMMIT``.
        - Otherwise: writes the override and a durable ``audit_outbox`` row in ONE
          ``BEGIN IMMEDIATE`` transaction, then immediately attempts to flush the outbox.
        """
        ts = at.isoformat()
        same_db = (
            isinstance(audit_log, SqliteAuditLog)
            and audit_log.db_path.resolve() == self.db_path.resolve()
        )
        if same_db:
            with self._lock, audit_log._lock, self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        """
                        UPDATE order_idempotency
                        SET status = 'OWNER_OVERRIDDEN_NOT_FILLED',
                            resolution_kind = 'OWNER_OVERRIDE',
                            evidence_ref = ?,
                            evidence_hash = ?,
                            evidence_content = ?,
                            resolved_by = ?,
                            resolved_at = ?,
                            last_error = ?,
                            updated_at = ?
                        WHERE idempotency_key = ?
                          AND status IN ('UNKNOWN', 'UNKNOWN_EXECUTION', 'IN_FLIGHT')
                        """,
                        (evidence_ref, evidence_hash, evidence_content, resolved_by, ts, reason, ts, key),
                    )
                    if (cur.rowcount or 0) != 1:
                        raise IdempotencyTransitionError(
                            f"Cannot owner-override idempotency key '{key}': not in an unresolved post-submission state"
                        )
                    _entry, anchor = audit_log.append_on_connection(conn, audit_event)
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            audit_log.publish_anchor(anchor)
            return

        # Separate DB / non-SQLite audit adapter: durable transactional outbox.
        event_json = json.dumps(
            {
                "event_type": audit_event.event_type,
                "actor_id": audit_event.actor_id,
                "actor_role": audit_event.actor_role.value,
                "payload": audit_event.payload,
                "severity": audit_event.severity,
                "run_id": audit_event.run_id,
                "schema_version": audit_event.schema_version,
            },
            sort_keys=True,
        )
        outbox_id = f"ob_{uuid4().hex}"
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    UPDATE order_idempotency
                    SET status = 'OWNER_OVERRIDDEN_NOT_FILLED',
                        resolution_kind = 'OWNER_OVERRIDE',
                        evidence_ref = ?,
                        evidence_hash = ?,
                        evidence_content = ?,
                        resolved_by = ?,
                        resolved_at = ?,
                        last_error = ?,
                        updated_at = ?
                    WHERE idempotency_key = ?
                      AND status IN ('UNKNOWN', 'UNKNOWN_EXECUTION', 'IN_FLIGHT')
                    """,
                    (evidence_ref, evidence_hash, evidence_content, resolved_by, ts, reason, ts, key),
                )
                if (cur.rowcount or 0) != 1:
                    raise IdempotencyTransitionError(
                        f"Cannot owner-override idempotency key '{key}': not in an unresolved post-submission state"
                    )
                conn.execute(
                    """
                    INSERT INTO audit_outbox (outbox_id, idempotency_key, event_json, status, created_at)
                    VALUES (?, ?, ?, 'PENDING', ?)
                    """,
                    (outbox_id, key, event_json, ts),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        self.flush_audit_outbox(audit_log)

    def list_pending_outbox(self) -> list[dict[str, str]]:
        """Return durable PENDING audit outbox records awaiting delivery."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM audit_outbox WHERE status = 'PENDING' ORDER BY created_at ASC"
            ).fetchall()
        return [{k: "" if v is None else str(v) for k, v in dict(r).items()} for r in rows]

    def flush_audit_outbox(self, audit_log: Any) -> int:
        """Deliver any PENDING audit_outbox events to audit_log and mark FLUSHED."""
        pending = self.list_pending_outbox()
        flushed = 0
        for row in pending:
            data = json.loads(row["event_json"])
            event = DomainEvent(
                event_type=str(data["event_type"]),
                actor_id=str(data["actor_id"]),
                actor_role=ActorRole(str(data["actor_role"])),
                payload=dict(data["payload"]),
                severity=str(data.get("severity", "WARNING")),
                run_id=data.get("run_id"),
                schema_version=str(data.get("schema_version", "1.0")),
            )
            audit_log.append(event)
            with self._lock, self._connect() as conn:
                conn.execute(
                    """
                    UPDATE audit_outbox
                    SET status = 'FLUSHED', flushed_at = ?
                    WHERE outbox_id = ? AND status = 'PENDING'
                    """,
                    (row["created_at"], row["outbox_id"]),
                )
            flushed += 1
        return flushed

    def get_record(self, key: str) -> dict[str, str] | None:
        """Return full durable idempotency record for inspection and audit verification."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM order_idempotency WHERE idempotency_key = ?", (key,)
            ).fetchone()
        if row is None:
            return None
        return {k: "" if v is None else str(v) for k, v in dict(row).items()}

    def release(self, key: str) -> None:
        """Release ONLY pre-submission CLAIMED rows (never UNKNOWN_EXECUTION/IN_FLIGHT)."""
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM order_idempotency WHERE idempotency_key = ? AND status = 'CLAIMED'",
                (key,),
            )

    def list_unresolved(self) -> list[tuple[str, str, str]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT idempotency_key, order_id, status
                FROM order_idempotency
                WHERE status IN ('CLAIMED', 'IN_FLIGHT', 'UNKNOWN', 'UNKNOWN_EXECUTION')
                """
            ).fetchall()
        return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]

    def list_approval_links(self) -> list[tuple[str, str, str, str]]:
        """Return (idempotency_key, order_id, approval_id, status) for recovery sync."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT idempotency_key, order_id, approval_id, status FROM order_idempotency"
            ).fetchall()
        return [(str(r[0]), str(r[1]), str(r[2]), str(r[3])) for r in rows]


class SqliteUsedApprovalStore:
    """Single-use ApprovedOrder consumption registry backed by SQLite."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS used_approvals (
                    approval_id TEXT PRIMARY KEY,
                    order_digest TEXT NOT NULL,
                    consumed_at TEXT NOT NULL
                )
                """
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def is_used(self, approval_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM used_approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
        return row is not None

    def try_consume(
        self,
        approval_id: str,
        order_digest: str,
        consumed_at: datetime,
    ) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO used_approvals (approval_id, order_digest, consumed_at)
                VALUES (?, ?, ?)
                """,
                (approval_id, order_digest, consumed_at.isoformat()),
            )
            return (cur.rowcount or 0) == 1


class InMemoryIdempotencyStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, tuple[str, str]] = {}
        self._meta: dict[str, dict[str, str]] = {}

    def exists(self, key: str) -> bool:
        with self._lock:
            return key in self._items

    def try_claim(self, key: str, order_id: str, claimed_at: datetime) -> bool:
        with self._lock:
            if key in self._items:
                return False
            self._items[key] = (order_id, "CLAIMED")
            self._meta[key] = {"idempotency_key": key, "order_id": order_id, "status": "CLAIMED", "broker_status": ""}
            return True

    def mark_in_flight(self, key: str, at: datetime) -> None:
        with self._lock:
            if key not in self._items or self._items[key][1] != "CLAIMED":
                raise IdempotencyTransitionError(f"Cannot mark '{key}' IN_FLIGHT: expected status CLAIMED")
            self._items[key] = (self._items[key][0], "IN_FLIGHT")
            self._meta[key]["status"] = "IN_FLIGHT"

    def mark_executed(self, key: str, fill_id: str, executed_at: datetime) -> None:
        with self._lock:
            if key not in self._items or self._items[key][1] not in ("CLAIMED", "IN_FLIGHT", "UNKNOWN", "UNKNOWN_EXECUTION"):
                raise IdempotencyTransitionError(f"Cannot mark '{key}' EXECUTED: missing or terminal state")
            order_id = self._items[key][0]
            self._items[key] = (order_id, "EXECUTED")
            self._meta[key] = {
                **self._meta[key],
                "status": "EXECUTED",
                "broker_status": "FILLED",
                "fill_id": fill_id,
            }

    def mark_unknown(self, key: str) -> None:
        with self._lock:
            if key not in self._items or self._items[key][1] not in ("CLAIMED", "IN_FLIGHT", "UNKNOWN", "UNKNOWN_EXECUTION"):
                raise IdempotencyTransitionError(f"Cannot mark '{key}' UNKNOWN_EXECUTION: missing or terminal state")
            self._items[key] = (self._items[key][0], "UNKNOWN_EXECUTION")
            self._meta[key]["status"] = "UNKNOWN_EXECUTION"

    def mark_confirmed_rejected(self, key: str, reason: str, at: datetime) -> None:
        with self._lock:
            if key not in self._items or self._items[key][1] not in ("CLAIMED", "IN_FLIGHT", "UNKNOWN", "UNKNOWN_EXECUTION"):
                raise IdempotencyTransitionError(f"Cannot mark '{key}' CONFIRMED_REJECTED: missing or terminal state")
            order_id = self._items[key][0]
            self._items[key] = (order_id, "CONFIRMED_REJECTED")
            self._meta[key] = {
                **self._meta[key],
                "status": "CONFIRMED_REJECTED",
                "broker_status": "REJECTED",
                "last_error": reason,
            }

    def mark_confirmed_not_submitted(self, key: str, reason: str, at: datetime) -> None:
        with self._lock:
            if key not in self._items or self._items[key][1] != "CLAIMED":
                raise IdempotencyTransitionError(
                    f"mark_confirmed_not_submitted('{key}') is permitted ONLY when status is CLAIMED"
                )
            self._items[key] = (self._items[key][0], "CONFIRMED_NOT_SUBMITTED")
            self._meta[key] = {
                **self._meta[key],
                "status": "CONFIRMED_NOT_SUBMITTED",
                "resolution_kind": "PRE_SUBMIT_ABORT",
                "broker_status": "NOT_FOUND",
                "last_error": reason,
            }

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
    ) -> None:
        with self._lock:
            if key not in self._items or self._items[key][1] not in ("UNKNOWN", "UNKNOWN_EXECUTION", "IN_FLIGHT"):
                raise IdempotencyTransitionError(
                    f"Cannot owner-override idempotency key '{key}': not in an unresolved post-submission state"
                )
            self._items[key] = (self._items[key][0], "OWNER_OVERRIDDEN_NOT_FILLED")
            self._meta[key] = {
                **self._meta[key],
                "status": "OWNER_OVERRIDDEN_NOT_FILLED",
                "resolution_kind": "OWNER_OVERRIDE",
                "evidence_ref": evidence_ref,
                "evidence_hash": evidence_hash,
                "evidence_content": evidence_content,
                "resolved_by": resolved_by,
                "resolved_at": at.isoformat(),
                "last_error": reason,
            }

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
        audit_event: DomainEvent,
    ) -> None:
        with self._lock:
            if key not in self._items or self._items[key][1] not in ("UNKNOWN", "UNKNOWN_EXECUTION", "IN_FLIGHT"):
                raise IdempotencyTransitionError(
                    f"Cannot owner-override idempotency key '{key}': not in an unresolved post-submission state"
                )
            prev_item = self._items[key]
            prev_meta = dict(self._meta[key])
            self._items[key] = (prev_item[0], "OWNER_OVERRIDDEN_NOT_FILLED")
            self._meta[key] = {
                **prev_meta,
                "status": "OWNER_OVERRIDDEN_NOT_FILLED",
                "resolution_kind": "OWNER_OVERRIDE",
                "evidence_ref": evidence_ref,
                "evidence_hash": evidence_hash,
                "evidence_content": evidence_content,
                "resolved_by": resolved_by,
                "resolved_at": at.isoformat(),
                "last_error": reason,
            }
            try:
                audit_log.append(audit_event)
            except Exception:
                self._items[key] = prev_item
                self._meta[key] = prev_meta
                raise

    def get_record(self, key: str) -> dict[str, str] | None:
        with self._lock:
            rec = self._meta.get(key)
            return dict(rec) if rec is not None else None

    def release(self, key: str) -> None:
        with self._lock:
            if key in self._items and self._items[key][1] == "CLAIMED":
                del self._items[key]
                self._meta.pop(key, None)

    def list_unresolved(self) -> list[tuple[str, str, str]]:
        with self._lock:
            return [
                (k, oid, st)
                for k, (oid, st) in self._items.items()
                if st in ("CLAIMED", "IN_FLIGHT", "UNKNOWN", "UNKNOWN_EXECUTION")
            ]


class InMemoryUsedApprovalStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._used: set[str] = set()

    def is_used(self, approval_id: str) -> bool:
        with self._lock:
            return approval_id in self._used

    def try_consume(
        self,
        approval_id: str,
        order_digest: str,
        consumed_at: datetime,
    ) -> bool:
        with self._lock:
            if approval_id in self._used:
                return False
            self._used.add(approval_id)
            return True
