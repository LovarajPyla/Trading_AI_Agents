"""Adapters for argon2id password hashing, replay-protected TOTP, and SQLite sessions."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from trading_firm.adapters.clock import SystemClock
from trading_firm.domain.web_auth import AuthConfig, Session, WebAuthService, validate_password_policy
from trading_firm.ports.clock import ClockPort


def _hash_session_id(raw_sid: str) -> str:
    return hashlib.sha256(raw_sid.encode("utf-8")).hexdigest()


class Argon2PasswordHasher:
    """argon2id password hasher (m=64 MiB, t=3, p=4)."""

    def __init__(self) -> None:
        self._ph = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4)

    def hash_password(self, plain: str) -> str:
        validate_password_policy(plain)
        return self._ph.hash(plain)

    def verify(self, plain: str, encoded_hash: str) -> bool:
        try:
            return bool(self._ph.verify(encoded_hash, plain))
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False


class PyOtpVerifier:
    """RFC 6238 TOTP verifier (6 digits, 30s period) with strict time-step replay protection."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_used_step: dict[str, int] = {}

    def verify_and_consume(self, code: str, secret: str, now_utc: datetime) -> bool:
        cleaned = code.strip().replace(" ", "")
        if not (len(cleaned) == 6 and cleaned.isdigit()):
            return False
        totp = pyotp.TOTP(secret)
        ts = now_utc.astimezone(UTC).timestamp()
        base_step = int(ts // totp.interval)
        # Check current step and +/- 1 window, rejecting any step <= last consumed step
        for offset in (0, -1, 1):
            step = base_step + offset
            step_time = datetime.fromtimestamp(step * totp.interval, tz=UTC)
            if totp.verify(cleaned, for_time=step_time, valid_window=0):
                secret_key = hashlib.sha256(secret.encode("utf-8")).hexdigest()
                with self._lock:
                    prev = self._last_used_step.get(secret_key, -1)
                    if step <= prev:
                        return False
                    self._last_used_step[secret_key] = step
                    return True
        return False


class SqliteSessionStore:
    """Server-side SQLite session store storing ONLY SHA-256 hashes of session IDs."""

    def __init__(self, *, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS web_sessions (
                    session_id_hash TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    role TEXT NOT NULL,
                    csrf_token TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    last_step_up_at TEXT
                )
                """
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _row_to_session(self, row: sqlite3.Row) -> Session:
        return Session(
            session_id_hash=str(row["session_id_hash"]),
            username=str(row["username"]),
            role=str(row["role"]),
            csrf_token=str(row["csrf_token"]),
            created_at=datetime.fromisoformat(str(row["created_at"])),
            expires_at=datetime.fromisoformat(str(row["expires_at"])),
            last_step_up_at=(
                datetime.fromisoformat(str(row["last_step_up_at"])) if row["last_step_up_at"] else None
            ),
        )

    def create(
        self,
        *,
        session_id: str,
        username: str,
        role: str,
        csrf_token: str,
        now_utc: datetime,
        ttl_seconds: int,
    ) -> Session:
        sid_hash = _hash_session_id(session_id)
        expires = now_utc.astimezone(UTC) + timedelta(seconds=ttl_seconds)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO web_sessions (
                    session_id_hash, username, role, csrf_token, created_at, expires_at, last_step_up_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL)
                """,
                (sid_hash, username, role, csrf_token, now_utc.astimezone(UTC).isoformat(), expires.isoformat()),
            )
        return Session(
            session_id_hash=sid_hash,
            username=username,
            role=role,
            csrf_token=csrf_token,
            created_at=now_utc.astimezone(UTC),
            expires_at=expires,
            last_step_up_at=None,
        )

    def get(self, session_id: str, now_utc: datetime) -> Session | None:
        sid_hash = _hash_session_id(session_id)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM web_sessions WHERE session_id_hash = ?", (sid_hash,)
            ).fetchone()
        if row is None:
            return None
        sess = self._row_to_session(row)
        if now_utc.astimezone(UTC) >= sess.expires_at.astimezone(UTC):
            self.revoke(session_id)
            return None
        return sess

    def mark_step_up(self, session_id: str, now_utc: datetime) -> None:
        sid_hash = _hash_session_id(session_id)
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE web_sessions SET last_step_up_at = ? WHERE session_id_hash = ?",
                (now_utc.astimezone(UTC).isoformat(), sid_hash),
            )

    def revoke(self, session_id: str) -> None:
        sid_hash = _hash_session_id(session_id)
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM web_sessions WHERE session_id_hash = ?", (sid_hash,))


def build_web_auth_from_env(
    *,
    db_path: Path,
    clock: ClockPort | None = None,
) -> WebAuthService:
    """Build fail-closed WebAuthService from environment variables (no silent defaults!)."""
    cfg = AuthConfig(
        owner_username=os.environ.get("TRADING_FIRM_OWNER_USERNAME", "").strip(),
        password_hash=os.environ.get("TRADING_FIRM_OWNER_PASSWORD_HASH", "").strip(),
        totp_secret=os.environ.get("TRADING_FIRM_OWNER_TOTP_SECRET", "").strip(),
        session_ttl_seconds=int(os.environ.get("TRADING_FIRM_SESSION_TTL_SECONDS", "900")),
        step_up_window_seconds=int(os.environ.get("TRADING_FIRM_STEP_UP_WINDOW_SECONDS", "120")),
        allow_public_bind=os.environ.get("TRADING_FIRM_ALLOW_PUBLIC_BIND", "").lower() == "true",
        cookie_secure=os.environ.get("TRADING_FIRM_COOKIE_SECURE", "true").lower() != "false",
    )
    return WebAuthService(
        config=cfg,
        password_hasher=Argon2PasswordHasher(),
        totp_verifier=PyOtpVerifier(),
        session_store=SqliteSessionStore(db_path=db_path),
        clock=clock or SystemClock(),
    )
