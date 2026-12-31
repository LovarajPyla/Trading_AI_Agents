"""Persistent SQLite idempotency & single-use approval stores (default), plus in-memory test fakes."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from pathlib import Path


class SqliteIdempotencyStore:
    """Default persistent idempotency store shared across restarts and workers."""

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

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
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

    def release(self, key: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM order_idempotency WHERE idempotency_key = ? AND status = 'CLAIMED'",
                (key,),
            )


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
        self._items: dict[str, str] = {}

    def exists(self, key: str) -> bool:
        with self._lock:
            return key in self._items

    def try_claim(self, key: str, order_id: str, claimed_at: datetime) -> bool:
        with self._lock:
            if key in self._items:
                return False
            self._items[key] = "CLAIMED"
            return True

    def mark_executed(self, key: str, fill_id: str, executed_at: datetime) -> None:
        with self._lock:
            self._items[key] = "EXECUTED"

    def release(self, key: str) -> None:
        with self._lock:
            if self._items.get(key) == "CLAIMED":
                del self._items[key]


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
