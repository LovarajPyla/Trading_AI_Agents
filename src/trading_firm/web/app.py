"""FastAPI REST API & live single-page dashboard for Owner Kill Switch, Approvals, Agents, Backtests & Audit Log."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from trading_firm.agents.firm import TradingFirm
from trading_firm.config import load_config
from trading_firm.models.schemas import DepartmentName

STATIC_DIR = Path(__file__).resolve().parent / "static"


class RunCycleRequest(BaseModel):
    goal: str = "Generate and audit monthly NIFTY 100 momentum rebalance orders"
    simulate_research_first_draft_defect: bool = False
    force_fail_department: DepartmentName | None = None


class KillTriggerRequest(BaseModel):
    reason: str = "Manual Owner emergency stop from Web Dashboard"


class KillResetRequest(BaseModel):
    note: str = "Owner verified system safe to resume"


class CloseAllRequest(BaseModel):
    confirmation: str


class ApprovalDecisionRequest(BaseModel):
    approve: bool
    note: str = ""


def _verify_owner_token(x_owner_token: str | None = Header(default=None)) -> None:
    expected = os.environ.get("TRADING_FIRM_OWNER_TOKEN", "").strip()
    if expected and x_owner_token != expected:
        raise HTTPException(status_code=403, detail="Invalid or missing X-Owner-Token header")


def create_app(firm: TradingFirm | None = None) -> FastAPI:
    application = FastAPI(
        title="AI Trading Firm Control Plane",
        version="0.1.0",
        description="Owner Kill Switch > CEO Agent > Research / Backtest / Execution > Order Gate > Paper Broker",
    )
    instance = firm or TradingFirm(load_config())
    application.state.firm = instance

    @application.get("/api/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "mode": instance.config.firm.mode, "kill_switch_armed": instance.kill_switch.is_armed()}

    @application.get("/api/status")
    def get_status() -> dict[str, Any]:
        return instance.get_status()

    @application.post("/api/cycle/run", dependencies=[Depends(_verify_owner_token)])
    def run_cycle(req: RunCycleRequest) -> dict[str, Any]:
        res = instance.run_cycle(
            goal=req.goal,
            simulate_research_first_draft_defect=req.simulate_research_first_draft_defect,
            force_fail_department=req.force_fail_department,
        )
        return res.model_dump(mode="json")

    @application.get("/api/cycle/latest")
    def latest_cycle() -> dict[str, Any]:
        if instance.last_cycle is None:
            return {"cycle": None}
        return {"cycle": instance.last_cycle.model_dump(mode="json")}

    @application.post("/api/backtest/in-sample")
    def run_in_sample_backtest() -> dict[str, Any]:
        rep = instance.run_backtest(in_sample_only=True)
        return rep.model_dump(mode="json")

    @application.post("/api/backtest/run", dependencies=[Depends(_verify_owner_token)])
    def run_backtest() -> dict[str, Any]:
        rep = instance.run_backtest(in_sample_only=False)
        return rep.model_dump(mode="json")

    @application.get("/api/backtest/latest")
    def latest_backtest() -> dict[str, Any]:
        if instance.last_backtest is None:
            return {"backtest": None}
        return {"backtest": instance.last_backtest.model_dump(mode="json")}

    @application.get("/api/approvals")
    def list_approvals(status: str | None = None, limit: int = 100) -> dict[str, Any]:
        items = instance.approvals.list_items(status=status, limit=limit)
        return {"items": [i.model_dump(mode="json") for i in items]}

    @application.post("/api/approvals/{approval_id}/decide", dependencies=[Depends(_verify_owner_token)])
    def decide_approval(approval_id: str, req: ApprovalDecisionRequest) -> dict[str, Any]:
        try:
            updated = instance.owner_decide_approval(
                approval_id, approve=req.approve, note=req.note
            )
            return updated.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, PermissionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.post("/api/kill-switch/trigger", dependencies=[Depends(_verify_owner_token)])
    def trigger_kill(req: KillTriggerRequest) -> dict[str, Any]:
        st = instance.owner_trigger_kill_switch(req.reason)
        return st.model_dump(mode="json")

    @application.post("/api/kill-switch/reset", dependencies=[Depends(_verify_owner_token)])
    def reset_kill(req: KillResetRequest) -> dict[str, Any]:
        st = instance.owner_reset_kill_switch(req.note)
        return st.model_dump(mode="json")

    @application.post("/api/positions/close-all", dependencies=[Depends(_verify_owner_token)])
    def close_all(req: CloseAllRequest) -> dict[str, Any]:
        try:
            fills = instance.owner_close_all_positions(req.confirmation)
            return {"closed_count": len(fills), "fills": [f.model_dump(mode="json") for f in fills]}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.get("/api/fills")
    def list_fills(limit: int = 100) -> dict[str, Any]:
        # Read-only fill reports safe for UI
        fills = instance._paper_broker_for_tests.get_fills(limit=limit)
        return {"fills": [f.model_dump(mode="json") for f in fills]}

    @application.get("/api/audit")
    def list_audit(limit: int = 120, severity: str | None = None) -> dict[str, Any]:
        events = instance.audit_log.list_events(limit=limit)
        if severity:
            events = [e for e in events if e["severity"] == severity.upper()]
        ok, count, detail = instance.audit_log.verify_integrity()
        return {
            "integrity": {"ok": ok, "count": count, "detail": detail},
            "events": events,
        }

    if STATIC_DIR.exists():
        application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @application.get("/")
    def serve_index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    return application


app = create_app()
