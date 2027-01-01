"""TDD tests for Slice 1 (F1 fail-closed owner auth + F7 web hardening)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pyotp
import pytest
from fastapi.testclient import TestClient

from trading_firm.adapters.clock import FixedClock
from trading_firm.adapters.web_auth import Argon2PasswordHasher, PyOtpVerifier, SqliteSessionStore
from trading_firm.agents.firm import TradingFirm
from trading_firm.config import load_config
from trading_firm.domain.web_auth import (
    AuthConfig,
    AuthConfigError,
    PublicBindRefusedError,
    WebAuthService,
    validate_bind_host,
    validate_password_policy,
)
from trading_firm.web import app as web_app_module
from trading_firm.web.app import create_app

PROJECT_ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 6, 15, 5, 0, tzinfo=UTC)
PASSWORD = "Correct-Horse-Battery-Staple-2026"
TOTP_SECRET = pyotp.random_base32()


def _make_auth(tmp_path: Path, *, cookie_secure: bool = True, clock: FixedClock | None = None):
    clk = clock or FixedClock(T0)
    hasher = Argon2PasswordHasher()
    pw_hash = hasher.hash_password(PASSWORD)
    cfg = AuthConfig(
        owner_username="owner",
        password_hash=pw_hash,
        totp_secret=TOTP_SECRET,
        session_ttl_seconds=900,
        step_up_window_seconds=120,
        max_failed_attempts=3,
        lockout_seconds=300,
        cookie_secure=cookie_secure,
    )
    sessions = SqliteSessionStore(db_path=tmp_path / "sessions.db")
    verifier = PyOtpVerifier()
    service = WebAuthService(
        config=cfg,
        password_hasher=hasher,
        totp_verifier=verifier,
        session_store=sessions,
        clock=clk,
    )
    return clk, service, pw_hash


def _make_firm(tmp_path: Path) -> TradingFirm:
    from tests.fixtures.synthetic_market_data import seed_fixture_store

    cfg = load_config(PROJECT_ROOT)
    cfg.firm.db_path = str(tmp_path / "firm.db")
    cfg.firm.kill_switch_file = str(tmp_path / "kill_switch.state")
    cfg.firm.audit_anchor_file = str(tmp_path / "audit_anchors.jsonl")
    cfg.firm.allow_dev_self_sign = True
    seed_fixture_store(cfg.firm.db_path)
    return TradingFirm(cfg, enforce_non_synthetic=False)


def _totp_at(clk: FixedClock) -> str:
    return pyotp.TOTP(TOTP_SECRET).at(clk.now_utc())


def test_no_module_level_app_and_no_test_broker_leak_in_web_app() -> None:
    assert not hasattr(web_app_module, "app"), "web.app must not construct app at import time"
    src = (PROJECT_ROOT / "src" / "trading_firm" / "web" / "app.py").read_text(encoding="utf-8")
    assert "_paper_broker_for_tests" not in src


def test_fail_closed_startup_and_bind_guard(tmp_path: Path) -> None:
    firm = _make_firm(tmp_path)
    # Missing AuthConfig / credentials must fail closed
    with pytest.raises(AuthConfigError):
        create_app(firm, auth_service=None)

    with pytest.raises(AuthConfigError):
        AuthConfig(owner_username="", password_hash="x", totp_secret=TOTP_SECRET).validate()
    with pytest.raises(AuthConfigError):
        AuthConfig(owner_username="owner", password_hash="", totp_secret=TOTP_SECRET).validate()
    with pytest.raises(AuthConfigError):
        AuthConfig(owner_username="owner", password_hash="not-argon2", totp_secret=TOTP_SECRET).validate()
    with pytest.raises(AuthConfigError):
        AuthConfig(owner_username="owner", password_hash="$argon2id$v=19$m=65536,t=3,p=4$x$y", totp_secret="").validate()

    # Password policy
    with pytest.raises(ValueError, match="12"):
        validate_password_policy("short")
    validate_password_policy(PASSWORD)

    # Public bind guard
    with pytest.raises(PublicBindRefusedError):
        validate_bind_host("0.0.0.0", allow_public_bind=False, cookie_secure=True)
    with pytest.raises(AuthConfigError):
        validate_bind_host("0.0.0.0", allow_public_bind=True, cookie_secure=False)
    validate_bind_host("127.0.0.1", allow_public_bind=False, cookie_secure=False)
    validate_bind_host("0.0.0.0", allow_public_bind=True, cookie_secure=True)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/api/auth/me", None),
        ("GET", "/api/status", None),
        ("GET", "/api/cycle/latest", None),
        ("GET", "/api/backtest/latest", None),
        ("GET", "/api/approvals", None),
        ("GET", "/api/fills", None),
        ("GET", "/api/audit", None),
        ("POST", "/api/cycle/run", {"goal": "x"}),
        ("POST", "/api/backtest/in-sample", None),
        ("POST", "/api/backtest/run", None),
        ("POST", "/api/approvals/apr_1/decide", {"approve": True}),
        ("POST", "/api/kill-switch/trigger", {"reason": "x"}),
        ("POST", "/api/kill-switch/reset", {"note": "x", "confirmation": "CONFIRM RESET"}),
        ("POST", "/api/positions/close-all", {"confirmation": "CONFIRM CLOSE ALL"}),
        ("POST", "/api/auth/step-up", {"totp_code": "123456"}),
        ("POST", "/api/auth/logout", None),
    ],
)
def test_every_route_except_health_and_login_requires_auth(
    tmp_path: Path, method: str, path: str, body: dict | None
) -> None:
    _, auth, _ = _make_auth(tmp_path)
    firm = _make_firm(tmp_path)
    client = TestClient(create_app(firm, auth_service=auth))

    resp = client.request(method, path, json=body)
    assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}"


def test_minimal_health_and_security_headers(tmp_path: Path) -> None:
    _, auth, _ = _make_auth(tmp_path)
    firm = _make_firm(tmp_path)
    client = TestClient(create_app(firm, auth_service=auth))

    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["cache-control"] == "no-store"


def test_login_totp_replay_lockout_csrf_step_up_pagination_and_logout(tmp_path: Path) -> None:
    clk, auth, _ = _make_auth(tmp_path, cookie_secure=False)
    firm = _make_firm(tmp_path)
    client = TestClient(create_app(firm, auth_service=auth))

    # Wrong password -> 401
    r_bad = client.post("/api/auth/login", json={"username": "owner", "password": "wrong", "totp_code": _totp_at(clk)})
    assert r_bad.status_code == 401

    # Wrong TOTP -> 401
    r_bad2 = client.post("/api/auth/login", json={"username": "owner", "password": PASSWORD, "totp_code": "000000"})
    assert r_bad2.status_code == 401

    # 3rd failure triggers lockout -> 429
    r_bad3 = client.post("/api/auth/login", json={"username": "owner", "password": "wrong", "totp_code": _totp_at(clk)})
    assert r_bad3.status_code == 429

    # Still locked before 300s expires even with valid password + TOTP
    r_locked = client.post("/api/auth/login", json={"username": "owner", "password": PASSWORD, "totp_code": _totp_at(clk)})
    assert r_locked.status_code == 429

    # Advance past lockout window -> valid login succeeds
    clk.advance(305)
    login_code = _totp_at(clk)
    r_ok = client.post("/api/auth/login", json={"username": "owner", "password": PASSWORD, "totp_code": login_code})
    assert r_ok.status_code == 200
    data = r_ok.json()
    csrf = data["csrf_token"]
    assert data["username"] == "owner" and data["role"] == "owner"
    set_cookie = r_ok.headers["set-cookie"].lower()
    assert "httponly" in set_cookie and "samesite=strict" in set_cookie

    # Reusing the exact same TOTP code in the same 30s window is rejected (replay defence)
    r_replay = client.post("/api/auth/login", json={"username": "owner", "password": PASSWORD, "totp_code": login_code})
    assert r_replay.status_code == 401

    # Authenticated GET works
    assert client.get("/api/status").status_code == 200
    assert client.get("/api/auth/me").status_code == 200

    # Pagination bounds enforced
    assert client.get("/api/audit?limit=9999").status_code == 422
    assert client.get("/api/fills?limit=0").status_code == 422
    assert client.get("/api/approvals?limit=20").status_code == 200

    # Mutating route WITHOUT CSRF -> 403
    assert client.post("/api/kill-switch/trigger", json={"reason": "no csrf"}).status_code == 403
    # Mutating route WITH wrong CSRF -> 403
    assert client.post(
        "/api/kill-switch/trigger",
        json={"reason": "bad csrf"},
        headers={"X-CSRF-Token": "wrong"},
    ).status_code == 403

    # Trigger kill switch WITH valid session + CSRF -> 200 (no step-up needed for emergency stop!)
    r_trig = client.post(
        "/api/kill-switch/trigger",
        json={"reason": "owner stop"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_trig.status_code == 200 and r_trig.json()["armed"] is True

    # Reset kill switch & Close All WITHOUT fresh step-up -> 403
    assert client.post(
        "/api/kill-switch/reset",
        json={"note": "try", "confirmation": "CONFIRM RESET"},
        headers={"X-CSRF-Token": csrf},
    ).status_code == 403
    assert client.post(
        "/api/positions/close-all",
        json={"confirmation": "CONFIRM CLOSE ALL"},
        headers={"X-CSRF-Token": csrf},
    ).status_code == 403

    # Step-up with REUSED login TOTP code in same window -> 401
    assert client.post(
        "/api/auth/step-up",
        json={"totp_code": login_code},
        headers={"X-CSRF-Token": csrf},
    ).status_code == 401

    # Advance 35s to next TOTP window -> fresh step-up succeeds
    clk.advance(35)
    fresh_code = _totp_at(clk)
    assert client.post(
        "/api/auth/step-up",
        json={"totp_code": fresh_code},
        headers={"X-CSRF-Token": csrf},
    ).status_code == 200

    # Wrong typed confirmation -> 400
    assert client.post(
        "/api/kill-switch/reset",
        json={"note": "try", "confirmation": "wrong"},
        headers={"X-CSRF-Token": csrf},
    ).status_code == 400

    # Fresh step-up + CONFIRM RESET -> 200
    r_res = client.post(
        "/api/kill-switch/reset",
        json={"note": "verified", "confirmation": "CONFIRM RESET"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_res.status_code == 200 and r_res.json()["armed"] is False

    # Logout revokes session -> 401
    assert client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert client.get("/api/status").status_code == 401


def test_auth_config_bounds_loopback_totp_expiry_and_env_builder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trading_firm.adapters.web_auth import build_web_auth_from_env
    from trading_firm.domain.web_auth import is_loopback_host

    valid_hash = "$argon2id$v=19$m=65536,t=3,p=4$x$y"
    # AuthConfig bounds checks
    with pytest.raises(AuthConfigError, match="session_ttl_seconds"):
        AuthConfig(
            owner_username="owner",
            password_hash=valid_hash,
            totp_secret=TOTP_SECRET,
            session_ttl_seconds=10,
        ).validate()
    with pytest.raises(AuthConfigError, match="step_up_window_seconds"):
        AuthConfig(
            owner_username="owner",
            password_hash=valid_hash,
            totp_secret=TOTP_SECRET,
            step_up_window_seconds=5,
        ).validate()
    with pytest.raises(AuthConfigError, match="cookie_secure"):
        AuthConfig(
            owner_username="owner",
            password_hash=valid_hash,
            totp_secret=TOTP_SECRET,
            allow_public_bind=True,
            cookie_secure=False,
        ).validate()

    # Loopback checks
    assert is_loopback_host("localhost") is True
    assert is_loopback_host("::1") is True
    assert is_loopback_host("not-an-ip.example") is False

    # Malformed TOTP rejected
    verifier = PyOtpVerifier()
    assert verifier.verify_and_consume("abc", TOTP_SECRET, T0) is False
    assert verifier.verify_and_consume("12345", TOTP_SECRET, T0) is False

    # Missing & expired session store behavior
    store = SqliteSessionStore(db_path=tmp_path / "exp_sessions.db")
    assert store.get("missing", T0) is None
    store.create(
        session_id="sid-1",
        username="owner",
        role="owner",
        csrf_token="csrf-1",
        now_utc=T0,
        ttl_seconds=60,
    )
    clk = FixedClock(T0)
    clk.advance(61)
    assert store.get("sid-1", clk.now_utc()) is None

    # build_web_auth_from_env fails closed when unset, succeeds when set
    for key in (
        "TRADING_FIRM_OWNER_USERNAME",
        "TRADING_FIRM_OWNER_PASSWORD_HASH",
        "TRADING_FIRM_OWNER_TOTP_SECRET",
    ):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(AuthConfigError):
        build_web_auth_from_env(db_path=tmp_path / "env_sessions.db", clock=clk)

    pw_hash = Argon2PasswordHasher().hash_password(PASSWORD)
    monkeypatch.setenv("TRADING_FIRM_OWNER_USERNAME", "owner")
    monkeypatch.setenv("TRADING_FIRM_OWNER_PASSWORD_HASH", pw_hash)
    monkeypatch.setenv("TRADING_FIRM_OWNER_TOTP_SECRET", TOTP_SECRET)
    svc = build_web_auth_from_env(db_path=tmp_path / "env_sessions.db", clock=clk)
    assert svc.config.owner_username == "owner"
    svc.logout(None)

