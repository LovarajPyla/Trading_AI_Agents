"""End-to-end FastAPI tests covering dashboard, firm cycle, approvals, kill switch, and audit integrity."""

from __future__ import annotations

from fastapi.testclient import TestClient

from trading_firm.agents.firm import TradingFirm
from trading_firm.web.app import create_app


def test_api_end_to_end_cycle_approval_kill_switch_and_audit(firm: TradingFirm) -> None:
    client = TestClient(create_app(firm))

    assert client.get("/api/health").json()["ok"] is True
    assert client.get("/").status_code == 200

    # Run full firm cycle
    cycle = client.post("/api/cycle/run", json={"goal": "API E2E rebalance"}).json()
    assert cycle["status"] == "AWAITING_OWNER_APPROVAL"
    assert len(cycle["proposed_approvals"]) >= 1

    # Approve and execute first proposed order through OrderGate
    first_id = cycle["proposed_approvals"][0]["approval_id"]
    decided = client.post(f"/api/approvals/{first_id}/decide", json={"approve": True, "note": "Looks good"}).json()
    assert decided["status"] == "EXECUTED"
    assert decided["fill"] is not None

    # Trigger Owner Kill Switch — cancels remaining pending orders & blocks new cycle
    ks = client.post("/api/kill-switch/trigger", json={"reason": "E2E test"}).json()
    assert ks["armed"] is True

    blocked_cycle = client.post("/api/cycle/run", json={"goal": "Should be blocked"}).json()
    assert blocked_cycle["status"] == "BLOCKED_KILL_SWITCH"

    # Reset kill switch
    ks2 = client.post("/api/kill-switch/reset", json={"note": "Safe"}).json()
    assert ks2["armed"] is False

    # Close all requires exact confirmation phrase
    bad_close = client.post("/api/positions/close-all", json={"confirmation": "nope"})
    assert bad_close.status_code == 400
    good_close = client.post("/api/positions/close-all", json={"confirmation": "CONFIRM CLOSE ALL"})
    assert good_close.status_code == 200
    assert good_close.json()["closed_count"] == 1

    # Audit log integrity check
    audit = client.get("/api/audit").json()
    assert audit["integrity"]["ok"] is True
    assert audit["integrity"]["count"] > 10

    # Snapshot persistence across restart
    reloaded = TradingFirm(firm.config)
    assert reloaded.last_cycle is not None
    assert reloaded.last_cycle.run_id == cycle["run_id"]
    assert reloaded.last_backtest is not None
