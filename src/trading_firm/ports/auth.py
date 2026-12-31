"""Ports for fail-closed owner web authentication (argon2id, TOTP, server-side sessions)."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from trading_firm.domain.web_auth import Session


class PasswordHasherPort(Protocol):
    def hash_password(self, plain: str) -> str: ...

    def verify(self, plain: str, encoded_hash: str) -> bool: ...


class TotpVerifierPort(Protocol):
    def verify_and_consume(self, code: str, secret: str, now_utc: datetime) -> bool: ...


class SessionStorePort(Protocol):
    def create(
        self,
        *,
        session_id: str,
        username: str,
        role: str,
        csrf_token: str,
        now_utc: datetime,
        ttl_seconds: int,
    ) -> Session: ...

    def get(self, session_id: str, now_utc: datetime) -> Session | None: ...

    def mark_step_up(self, session_id: str, now_utc: datetime) -> None: ...

    def revoke(self, session_id: str) -> None: ...
