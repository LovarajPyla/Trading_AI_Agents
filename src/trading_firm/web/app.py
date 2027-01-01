"""FastAPI REST API & dashboard with fail-closed Owner authentication (Slice 1 / F1).

Security invariants enforced here:
- No module-level ``app = create_app()``; callers must explicitly supply a ``WebAuthService``.
- Every ``/api/*`` endpoint (reads AND writes) requires an authenticated server-side session,
  except minimal ``GET /api/health`` (``{"ok": true}``) and ``POST /api/auth/login``.
- Every mutating endpoint (except login) requires a constant-time verified ``X-CSRF-Token``.
- Reset Kill Switch and Close All Positions additionally require a fresh TOTP step-up window
  AND an explicit typed confirmation phrase.
- Security response headers (CSP with ``frame-ancestors 'none'``, ``X-Frame-Options: DENY``,
  ``X-Content-Type-Options: nosniff``, ``Referrer-Policy: no-referrer``, ``Cache-Control: no-store``).
- Pagination bounds enforced on list endpoints (``1 <= limit <= 200``).
- Read-only fills come through ``TradingFirm.get_fills`` (no private broker handle access).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from trading_firm.agents.control_view import audit_entry_to_dict
from trading_firm.agents.firm import TradingFirm
from trading_firm.config import load_config
from trading_firm.domain.web_auth import (
    AuthConfigError,
    CsrfError,
    InvalidCredentialsError,
    LoginLockedOutError,
    Session,
    StepUpRequiredError,
    WebAuthService,
    verify_csrf,
)
from trading_firm.models.schemas import DepartmentName

STATIC_DIR = Path(__file__).resolve().parent / "static"
SESSION_COOKIE_NAME = "tf_session"
KILL_RESET_PHRASE = "CONFIRM RESET"
_CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)


class LoginRequest(BaseModel):
    username: str
    password: str
    totp_code: str


class StepUpRequest(BaseModel):
    totp_code: str


class RunCycleRequest(BaseModel):
    goal: str = "Generate and audit monthly NIFTY 100 momentum rebalance orders"
    simulate_research_first_draft_defect: bool = False
    force_fail_department: DepartmentName | None = None


class KillTriggerRequest(BaseModel):
    reason: str = "Manual Owner emergency stop from Web Dashboard"


class KillResetRequest(BaseModel):
    note: str = "Owner verified system safe to resume"
    confirmation: str = ""


class CloseAllRequest(BaseModel):
    confirmation: str


class ApprovalDecisionRequest(BaseModel):
    approve: bool
    note: str = ""
    signed_approval: dict[str, Any] | None = None


def _session_payload(session: Session, auth_service: WebAuthService) -> dict[str, Any]:
    return {
        "username": session.username,
        "role": session.role,
        "csrf_token": session.csrf_token,
        "expires_at": session.expires_at.isoformat(),
        "step_up_valid": auth_service.is_step_up_valid(session),
    }


def _client_key(request: Request) -> str:
    return request.client.host if request.client is not None else "unknown"


def _set_session_cookie(response: Response, raw_sid: str, auth_service: WebAuthService) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_sid,
        max_age=auth_service.config.session_ttl_seconds,
        httponly=True,
        secure=auth_service.config.cookie_secure,
        samesite="strict",
        path="/",
    )


def _clear_session_cookie(response: Response, auth_service: WebAuthService) -> None:
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        httponly=True,
        secure=auth_service.config.cookie_secure,
        samesite="strict",
        path="/",
    )


def create_app(
    firm: TradingFirm | None = None,
    *,
    auth_service: WebAuthService | None = None,
) -> FastAPI:
    """App factory that refuses to start unless a validated ``WebAuthService`` is supplied."""
    if auth_service is None:
        raise AuthConfigError(
            "Fail-closed authentication requires an explicit WebAuthService; "
            "configure TRADING_FIRM_OWNER_USERNAME, TRADING_FIRM_OWNER_PASSWORD_HASH, "
            "and TRADING_FIRM_OWNER_TOTP_SECRET (run: trading-firm auth init-owner)."
        )

    instance = firm if firm is not None else TradingFirm(load_config())
    application = FastAPI(
        title="AI Trading Firm Control Plane",
        version="0.2.0",
        description="Owner Kill Switch > CEO Agent > Research / Backtest / Execution > Order Gate > Paper Broker",
    )
    application.state.firm = instance
    application.state.auth_service = auth_service

    @application.middleware("http")
    async def security_headers(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = _CSP_POLICY
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def require_session(
        tf_session: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
    ) -> tuple[str, Session]:
        session = auth_service.get_session(tf_session)
        if session is None or tf_session is None:
            raise HTTPException(status_code=401, detail="Authentication required")
        return tf_session, session

    def require_csrf(
        auth_ctx: tuple[str, Session] = Depends(require_session),
        x_csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    ) -> tuple[str, Session]:
        raw_sid, session = auth_ctx
        try:
            verify_csrf(session.csrf_token, x_csrf_token)
        except CsrfError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return raw_sid, session

    def require_step_up(
        auth_ctx: tuple[str, Session] = Depends(require_csrf),
    ) -> tuple[str, Session]:
        raw_sid, session = auth_ctx
        try:
            auth_service.require_step_up(session)
        except StepUpRequiredError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return raw_sid, session

    # ---- Public minimal liveness & auth entry points ----

    @application.get("/api/health")
    def health() -> dict[str, bool]:
        # Intentionally minimal: never leak mode, positions, or kill-switch state pre-auth.
        return {"ok": True}

    @application.post("/api/auth/login")
    def login(req: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        try:
            raw_sid, session = auth_service.login(
                username=req.username,
                password=req.password,
                totp_code=req.totp_code,
                client_key=_client_key(request),
            )
        except LoginLockedOutError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except InvalidCredentialsError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        _set_session_cookie(response, raw_sid, auth_service)
        return _session_payload(session, auth_service)

    @application.get("/api/auth/me")
    def auth_me(auth_ctx: tuple[str, Session] = Depends(require_session)) -> dict[str, Any]:
        _, session = auth_ctx
        return _session_payload(session, auth_service)

    @application.post("/api/auth/step-up")
    def auth_step_up(
        req: StepUpRequest,
        auth_ctx: tuple[str, Session] = Depends(require_csrf),
    ) -> dict[str, Any]:
        raw_sid, _ = auth_ctx
        try:
            auth_service.step_up(raw_sid, req.totp_code)
        except InvalidCredentialsError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        updated = auth_service.get_session(raw_sid)
        if updated is None:
            raise HTTPException(status_code=401, detail="Session expired")
        return _session_payload(updated, auth_service)

    @application.post("/api/auth/logout")
    def logout(
        response: Response,
        auth_ctx: tuple[str, Session] = Depends(require_csrf),
    ) -> dict[str, bool]:
        raw_sid, _ = auth_ctx
        auth_service.logout(raw_sid)
        _clear_session_cookie(response, auth_service)
        return {"ok": True}

    # ---- Authenticated read endpoints ----

    @application.get("/api/status", dependencies=[Depends(require_session)])
    def get_status() -> dict[str, Any]:
        return instance.get_status()

    @application.get("/api/cycle/latest", dependencies=[Depends(require_session)])
    def latest_cycle() -> dict[str, Any]:
        if instance.last_cycle is None:
            return {"cycle": None}
        return {"cycle": instance.last_cycle.model_dump(mode="json")}

    @application.get("/api/backtest/latest", dependencies=[Depends(require_session)])
    def latest_backtest() -> dict[str, Any]:
        if instance.last_backtest is None:
            return {"backtest": None}
        return {"backtest": instance.last_backtest.model_dump(mode="json")}

    @application.get("/api/approvals", dependencies=[Depends(require_session)])
    def list_approvals(
        status: str | None = None,
        limit: int = Query(default=100, ge=1, le=200),
    ) -> dict[str, Any]:
        items = instance.approvals.list_items(status=status, limit=limit)
        return {"items": [i.model_dump(mode="json") for i in items]}

    @application.get("/api/fills", dependencies=[Depends(require_session)])
    def list_fills(limit: int = Query(default=100, ge=1, le=200)) -> dict[str, Any]:
        fills = instance.get_fills(limit=limit)
        return {"fills": [f.model_dump(mode="json") for f in fills]}

    @application.get("/api/audit", dependencies=[Depends(require_session)])
    def list_audit(
        limit: int = Query(default=120, ge=1, le=200),
        severity: str | None = None,
    ) -> dict[str, Any]:
        events = [audit_entry_to_dict(e) for e in instance.audit_log.list_events(limit=limit)]
        if severity:
            events = [e for e in events if e["severity"] == severity.upper()]
        integrity = instance.audit_log.verify_integrity()
        return {
            "integrity": {
                "ok": integrity.ok,
                "count": integrity.entry_count,
                "anchored_seq": integrity.anchored_seq,
                "detail": integrity.detail,
            },
            "events": events,
        }

    # ---- Authenticated + CSRF-protected mutating endpoints ----

    @application.post("/api/cycle/run", dependencies=[Depends(require_csrf)])
    def run_cycle(req: RunCycleRequest) -> dict[str, Any]:
        res = instance.run_cycle(
            goal=req.goal,
            simulate_research_first_draft_defect=req.simulate_research_first_draft_defect,
            force_fail_department=req.force_fail_department,
        )
        return res.model_dump(mode="json")

    @application.post("/api/backtest/in-sample", dependencies=[Depends(require_csrf)])
    def run_in_sample_backtest() -> dict[str, Any]:
        rep = instance.run_backtest(in_sample_only=True)
        return rep.model_dump(mode="json")

    @application.post("/api/backtest/run", dependencies=[Depends(require_csrf)])
    def run_backtest() -> dict[str, Any]:
        from trading_firm.domain.holdout import HoldoutAlreadyUsedError

        try:
            rep = instance.run_backtest(in_sample_only=False)
        except HoldoutAlreadyUsedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return rep.model_dump(mode="json")

    @application.post("/api/approvals/{approval_id}/decide", dependencies=[Depends(require_csrf)])
    def decide_approval(approval_id: str, req: ApprovalDecisionRequest) -> dict[str, Any]:
        try:
            updated = instance.owner_decide_approval(
                approval_id,
                approve=req.approve,
                note=req.note,
                signed_approval=req.signed_approval,
            )
            return updated.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @application.post("/api/kill-switch/trigger", dependencies=[Depends(require_csrf)])
    def trigger_kill(req: KillTriggerRequest) -> dict[str, Any]:
        # Emergency stop deliberately does NOT require step-up so Owner can halt fast.
        st = instance.owner_trigger_kill_switch(req.reason)
        return st.model_dump(mode="json")

    # ---- Step-up TOTP + typed confirmation endpoints ----

    @application.post("/api/kill-switch/reset", dependencies=[Depends(require_step_up)])
    def reset_kill(req: KillResetRequest) -> dict[str, Any]:
        if req.confirmation.strip() != KILL_RESET_PHRASE:
            raise HTTPException(
                status_code=400,
                detail=f"Explicit confirmation phrase '{KILL_RESET_PHRASE}' is required.",
            )
        st = instance.owner_reset_kill_switch(req.note)
        return st.model_dump(mode="json")

    @application.post("/api/positions/close-all", dependencies=[Depends(require_step_up)])
    def close_all(req: CloseAllRequest) -> dict[str, Any]:
        try:
            fills = instance.owner_close_all_positions(req.confirmation)
            return {"closed_count": len(fills), "fills": [f.model_dump(mode="json") for f in fills]}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if STATIC_DIR.exists():
        application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @application.get("/")
    def serve_index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    return application
