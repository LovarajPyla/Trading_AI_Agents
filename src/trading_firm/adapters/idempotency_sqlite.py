"""Persistent SQLite idempotency & single-use approval stores with atomic cross-table claims."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from pathlib import Path


class SqliteIdempotencyStore:
    """Default persistent idempotency + used-approval coordinator shared across restarts.

    States in ``order_idempotency``: ``CLAIMED``, ``EXECUTED``, ``UNKNOWN`` (never auto-retried;
    resolved only via broker lookup). ``RELEASED`` rows are deleted when confirmed absent at broker.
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
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO order_idempotency (idempotency_key, order_id, status, claimed_at)
                VALUES (?, ?, 'CLAIMED', ?)
                """,
                (key, order_id, claimed_at.isoformat()),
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
                    INSERT OR IGNORE INTO order_idempotency (idempotency_key, order_id, status, claimed_at)
                    VALUES (?, ?, 'CLAIMED', ?)
                    """,
                    (idempotency_key, order_id, ts),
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

    def mark_executed(self, key: str, fill_id: str, executed_at: datetime) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE order_idempotency
                SET status = 'EXECUTED', fill_id = ?, executed_at = ?
                WHERE idempotency_key = ?
                """,
                (fill_id, executed_at.isoformat(), key),
            )

    def mark_unknown(self, key: str) -> None:
        """Mark ambiguous broker outcome UNKNOWN so it is resolved by lookup, never auto-retried."""
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE order_idempotency SET status = 'UNKNOWN' WHERE idempotency_key = ? AND status = 'CLAIMED'",
                (key,),
            )

    def release(self, key: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM order_idempotency WHERE idempotency_key = ? AND status IN ('CLAIMED', 'UNKNOWN')",
                (key,),
            )

    def list_unresolved(self) -> list[tuple[str, str, str]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT idempotency_key, order_id, status FROM order_idempotency WHERE status IN ('CLAIMED', 'UNKNOWN')"
            ).fetchall()
        return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]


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

    def exists(self, key: str) -> bool:
        with self._lock:
            return key in self._items

    def try_claim(self, key: str, order_id: str, claimed_at: datetime) -> bool:
        with self._lock:
            if key in self._items:
                return False
            self._items[key] = (order_id, "CLAIMED")
            return True

    def mark_executed(self, key: str, fill_id: str, executed_at: datetime) -> None:
        with self._lock:
            order_id = self._items.get(key, ("", ""))[0]
            self._items[key] = (order_id, "EXECUTED")

    def mark_unknown(self, key: str) -> None:
        with self._lock:
            if key in self._items and self._items[key][1] == "CLAIMED":
                self._items[key] = (self._items[key][0], "UNKNOWN")

    def release(self, key: str) -> None:
        with self._lock:
            if key in self._items and self._items[key][1] in ("CLAIMED", "UNKNOWN"):
                del self._items[key]

    def list_unresolved(self) -> list[tuple[str, str, str]]:
        with self._lock:
            return [
                (k, oid, st)
                for k, (oid, st) in self._items.items()
                if st in ("CLAIMED", "UNKNOWN")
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
