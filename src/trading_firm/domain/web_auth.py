"""Pure stdlib web-authentication domain logic (F1 fail-closed).

Zero third-party imports, zero I/O, zero wall-clock globals.
Enforces argon2id config validation, password policy, login rate-limit/lockout,
constant-time CSRF verification, step-up freshness, and loopback bind guards.
"""

from __future__ import annotations

import hmac
import ipaddress
import secrets
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from trading_firm.ports.auth import PasswordHasherPort, SessionStorePort, TotpVerifierPort
    from trading_firm.ports.clock import ClockPort

MIN_PASSWORD_LENGTH = 12


class AuthConfigError(RuntimeError):
    """Raised when required owner authentication configuration is missing or unsafe."""


class PublicBindRefusedError(RuntimeError):
    """Raised when attempting to bind to a non-loopback address without explicit opt-in."""


class InvalidCredentialsError(PermissionError):
    """Raised when username, password, or TOTP verification fails."""


class LoginLockedOutError(PermissionError):
    """Raised when too many failed login attempts trigger a temporary lockout."""


class CsrfError(PermissionError):
    """Raised when a mutating request lacks a matching CSRF token."""


class StepUpRequiredError(PermissionError):
    """Raised when a sensitive action lacks a fresh TOTP step-up re-authentication."""


@dataclass(frozen=True)
class AuthConfig:
    owner_username: str
    password_hash: str
    totp_secret: str
    session_ttl_seconds: int = 900
    step_up_window_seconds: int = 120
    max_failed_attempts: int = 5
    lockout_seconds: int = 900
    allow_public_bind: bool = False
    cookie_secure: bool = True

    def validate(self) -> None:
        if not self.owner_username.strip():
            raise AuthConfigError("TRADING_FIRM_OWNER_USERNAME must be configured")
        if not self.password_hash.startswith("$argon2id$"):
            raise AuthConfigError(
                "TRADING_FIRM_OWNER_PASSWORD_HASH must be a valid argon2id hash (run: trading-firm auth init-owner)"
            )
        if not self.totp_secret.strip():
            raise AuthConfigError("TRADING_FIRM_OWNER_TOTP_SECRET must be configured")
        if self.session_ttl_seconds < 60 or self.session_ttl_seconds > 86400:
            raise AuthConfigError("session_ttl_seconds must be between 60 and 86400")
        if self.step_up_window_seconds < 30 or self.step_up_window_seconds > 600:
            raise AuthConfigError("step_up_window_seconds must be between 30 and 600")
        if self.allow_public_bind and not self.cookie_secure:
            raise AuthConfigError("cookie_secure must be True when allow_public_bind is enabled")


@dataclass(frozen=True)
class Session:
    session_id_hash: str
    username: str
    role: str
    csrf_token: str
    created_at: datetime
    expires_at: datetime
    last_step_up_at: datetime | None = None


def validate_password_policy(plain: str) -> None:
    if len(plain) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters long")


def is_loopback_host(host: str) -> bool:
    normalized = host.strip().lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def validate_bind_host(host: str, *, allow_public_bind: bool, cookie_secure: bool) -> None:
    """Refuse non-loopback bind unless explicitly allowed AND secure cookies are enabled."""
    if not is_loopback_host(host):
        if not allow_public_bind:
            raise PublicBindRefusedError(
                f"Refusing to bind dashboard to non-loopback host '{host}' without explicit "
                "TRADING_FIRM_ALLOW_PUBLIC_BIND=true and authenticated HTTPS."
            )
        if not cookie_secure:
            raise AuthConfigError("cookie_secure must be True for non-loopback binds")


def verify_csrf(expected_token: str, provided_token: str | None) -> None:
    if not provided_token or not hmac.compare_digest(expected_token, provided_token):
        raise CsrfError("Missing or invalid X-CSRF-Token header")


class LoginLimiter:
    """In-memory per-client failed-login tracker using injected ClockPort."""

    def __init__(self, *, max_attempts: int, lockout_seconds: int, clock: ClockPort) -> None:
        self._max_attempts = max_attempts
        self._lockout_seconds = lockout_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: dict[str, int] = {}
        self._locked_until: dict[str, datetime] = {}

    def assert_not_locked(self, key: str) -> None:
        now = self._clock.now_utc()
        with self._lock:
            until = self._locked_until.get(key)
            if until is not None:
                if now < until:
                    raise LoginLockedOutError("Too many failed login attempts; temporarily locked out")
                del self._locked_until[key]
                self._failures.pop(key, None)

    def record_failure(self, key: str) -> None:
        now = self._clock.now_utc()
        with self._lock:
            count = self._failures.get(key, 0) + 1
            self._failures[key] = count
            if count >= self._max_attempts:
                self._locked_until[key] = now + timedelta(seconds=self._lockout_seconds)

    def record_success(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)


class WebAuthService:
    """Coordinates fail-closed Owner login, TOTP replay defence, sessions, CSRF, and step-up."""

    def __init__(
        self,
        *,
        config: AuthConfig,
        password_hasher: PasswordHasherPort,
        totp_verifier: TotpVerifierPort,
        session_store: SessionStorePort,
        clock: ClockPort,
    ) -> None:
        config.validate()
        self.config = config
        self._hasher = password_hasher
        self._totp = totp_verifier
        self._sessions = session_store
        self._clock = clock
        self._limiter = LoginLimiter(
            max_attempts=config.max_failed_attempts,
            lockout_seconds=config.lockout_seconds,
            clock=clock,
        )

    def login(
        self,
        *,
        username: str,
        password: str,
        totp_code: str,
        client_key: str,
    ) -> tuple[str, Session]:
        self._limiter.assert_not_locked(client_key)
        now = self._clock.now_utc()
        user_ok = hmac.compare_digest(username.strip(), self.config.owner_username)
        pw_ok = self._hasher.verify(password, self.config.password_hash)
        # Only consume a TOTP step after username + password match so failed guesses cannot burn a valid code
        totp_ok = self._totp.verify_and_consume(totp_code, self.config.totp_secret, now) if (user_ok and pw_ok) else False
        if not (user_ok and pw_ok and totp_ok):
            self._limiter.record_failure(client_key)
            # Re-check so the attempt hitting max_attempts returns lockout immediately
            self._limiter.assert_not_locked(client_key)
            raise InvalidCredentialsError("Invalid username, password, or TOTP code")

        self._limiter.record_success(client_key)
        raw_sid = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        session = self._sessions.create(
            session_id=raw_sid,
            username=self.config.owner_username,
            role="owner",
            csrf_token=csrf,
            now_utc=now,
            ttl_seconds=self.config.session_ttl_seconds,
        )
        return raw_sid, session

    def get_session(self, raw_session_id: str | None) -> Session | None:
        if not raw_session_id:
            return None
        return self._sessions.get(raw_session_id, self._clock.now_utc())

    def logout(self, raw_session_id: str | None) -> None:
        if raw_session_id:
            self._sessions.revoke(raw_session_id)

    def step_up(self, raw_session_id: str, totp_code: str) -> None:
        now = self._clock.now_utc()
        if not self._totp.verify_and_consume(totp_code, self.config.totp_secret, now):
            raise InvalidCredentialsError("Invalid or already-used TOTP code for step-up")
        self._sessions.mark_step_up(raw_session_id, now)

    def is_step_up_valid(self, session: Session) -> bool:
        if session.last_step_up_at is None:
            return False
        now = self._clock.now_utc().astimezone(UTC)
        age = (now - session.last_step_up_at.astimezone(UTC)).total_seconds()
        return 0 <= age <= self.config.step_up_window_seconds

    def require_step_up(self, session: Session) -> None:
        if not self.is_step_up_valid(session):
            raise StepUpRequiredError(
                "Fresh TOTP step-up re-authentication required for this action"
            )
