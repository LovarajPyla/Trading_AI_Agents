"""End-to-end FastAPI tests covering fail-closed auth, firm cycle, approvals, kill switch, and audit integrity."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pyotp
from fastapi.testclient import TestClient

from trading_firm.adapters.clock import FixedClock
from trading_firm.adapters.web_auth import Argon2PasswordHasher, PyOtpVerifier, SqliteSessionStore
from trading_firm.agents.firm import TradingFirm
from trading_firm.domain.web_auth import AuthConfig, WebAuthService
from trading_firm.web.app import create_app

_T0 = datetime(2026, 6, 15, 5, 0, tzinfo=UTC)
_PASSWORD = "Correct-Horse-Battery-Staple-2026"
_TOTP_SECRET = pyotp.random_base32()


def _make_auth(tmp_path: Path) -> tuple[FixedClock, WebAuthService]:
    clk = FixedClock(_T0)
    hasher = Argon2PasswordHasher()
    cfg = AuthConfig(
        owner_username="owner",
        password_hash=hasher.hash_password(_PASSWORD),
        totp_secret=_TOTP_SECRET,
        session_ttl_seconds=900,
        step_up_window_seconds=120,
        cookie_secure=False,
    )
    service = WebAuthService(
        config=cfg,
        password_hasher=hasher,
        totp_verifier=PyOtpVerifier(),
        session_store=SqliteSessionStore(db_path=tmp_path / "api_sessions.db"),
        clock=clk,
    )
    return clk, service


def test_api_end_to_end_cycle_approval_kill_switch_and_audit(firm: TradingFirm, tmp_path: Path) -> None:
    clk, auth = _make_auth(tmp_path)
    client = TestClient(create_app(firm, auth_service=auth))

    # Minimal public health + index page load (login overlay handles unauth state in browser)
    assert client.get("/api/health").json() == {"ok": True}
    assert client.get("/").status_code == 200

    # Unauthenticated read/write are refused
    assert client.get("/api/status").status_code == 401
    assert client.post("/api/cycle/run", json={"goal": "blocked"}).status_code == 401

    # Login with password + TOTP
    login_resp = client.post(
        "/api/auth/login",
        json={
            "username": "owner",
            "password": _PASSWORD,
            "totp_code": pyotp.TOTP(_TOTP_SECRET).at(clk.now_utc()),
        },
    )
    assert login_resp.status_code == 200
    headers = {"X-CSRF-Token": login_resp.json()["csrf_token"]}

    # Run full firm cycle
    cycle = client.post("/api/cycle/run", json={"goal": "API E2E rebalance"}, headers=headers).json()
    assert cycle["status"] == "AWAITING_OWNER_APPROVAL"
    assert len(cycle["proposed_approvals"]) >= 1

    # Approve and execute first proposed order through OrderGate
    first_id = cycle["proposed_approvals"][0]["approval_id"]
    decided = client.post(
        f"/api/approvals/{first_id}/decide",
        json={"approve": True, "note": "Looks good"},
        headers=headers,
    ).json()
    assert decided["status"] == "EXECUTED"
    assert decided["fill"] is not None

    # Trigger Owner Kill Switch — cancels remaining pending orders & blocks new cycle
    ks = client.post("/api/kill-switch/trigger", json={"reason": "E2E test"}, headers=headers).json()
    assert ks["armed"] is True

    blocked_cycle = client.post("/api/cycle/run", json={"goal": "Should be blocked"}, headers=headers).json()
    assert blocked_cycle["status"] == "BLOCKED_KILL_SWITCH"

    # Advance to next TOTP window and perform step-up for sensitive Reset & Close All
    clk.advance(35)
    step = client.post(
        "/api/auth/step-up",
        json={"totp_code": pyotp.TOTP(_TOTP_SECRET).at(clk.now_utc())},
        headers=headers,
    )
    assert step.status_code == 200

    # Reset kill switch (requires step-up + CONFIRM RESET)
    ks2 = client.post(
        "/api/kill-switch/reset",
        json={"note": "Safe", "confirmation": "CONFIRM RESET"},
        headers=headers,
    ).json()
    assert ks2["armed"] is False

    # Close all requires exact confirmation phrase
    bad_close = client.post("/api/positions/close-all", json={"confirmation": "nope"}, headers=headers)
    assert bad_close.status_code == 400
    good_close = client.post(
        "/api/positions/close-all",
        json={"confirmation": "CONFIRM CLOSE ALL"},
        headers=headers,
    )
    assert good_close.status_code == 200
    assert good_close.json()["closed_count"] == 1

    # Audit log integrity check + fills endpoint (no _paper_broker_for_tests leak)
    fills = client.get("/api/fills?limit=20").json()
    assert len(fills["fills"]) >= 1
    audit = client.get("/api/audit?limit=120").json()
    assert audit["integrity"]["ok"] is True
    assert audit["integrity"]["count"] > 10

    # Snapshot persistence across restart
    reloaded = TradingFirm(firm.config)
    assert reloaded.last_cycle is not None
    assert reloaded.last_cycle.run_id == cycle["run_id"]
    assert reloaded.last_backtest is not None
