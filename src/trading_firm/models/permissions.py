"""Explicit permission matrix enforcing PDF Part 2 (Owner > CEO > Department Agents)."""

from __future__ import annotations

from enum import StrEnum

from trading_firm.models.schemas import ActorType


class PermissionAction(StrEnum):
    ASSIGN_TASKS = "assign_tasks"
    STOP_AGENT = "stop_agent"
    READ_DATA = "read_data"
    WRITE_REPORTS = "write_reports"
    PROPOSE_ORDERS = "propose_orders"
    APPROVE_ORDERS = "approve_orders"
    CHANGE_RISK_LIMITS = "change_risk_limits"
    DEPLOY_CODE = "deploy_code"
    TRIGGER_KILL_SWITCH = "trigger_kill_switch"
    RESET_KILL_SWITCH = "reset_kill_switch"
    CLOSE_ALL_POSITIONS = "close_all_positions"
    APPROVE_OWN_WORK = "approve_own_work"


# Exact table from PDF Part 2
PERMISSION_MATRIX: dict[PermissionAction, set[ActorType]] = {
    PermissionAction.ASSIGN_TASKS: {ActorType.OWNER, ActorType.CEO},
    PermissionAction.STOP_AGENT: {ActorType.OWNER, ActorType.CEO},
    PermissionAction.READ_DATA: {
        ActorType.OWNER,
        ActorType.CEO,
        ActorType.RESEARCH_DEPT,
        ActorType.BACKTEST_DEPT,
        ActorType.EXECUTION_DEPT,
        ActorType.CONTROL_LAYER,
    },
    PermissionAction.WRITE_REPORTS: {
        ActorType.OWNER,
        ActorType.CEO,
        ActorType.RESEARCH_DEPT,
        ActorType.BACKTEST_DEPT,
        ActorType.EXECUTION_DEPT,
        ActorType.CONTROL_LAYER,
    },
    PermissionAction.PROPOSE_ORDERS: {
        ActorType.OWNER,
        ActorType.CEO,
        ActorType.EXECUTION_DEPT,
    },
    PermissionAction.APPROVE_ORDERS: {ActorType.OWNER},
    PermissionAction.CHANGE_RISK_LIMITS: {ActorType.OWNER},
    PermissionAction.DEPLOY_CODE: {ActorType.OWNER},
    PermissionAction.TRIGGER_KILL_SWITCH: {
        ActorType.OWNER,
        ActorType.CEO,
        ActorType.RESEARCH_DEPT,
        ActorType.BACKTEST_DEPT,
        ActorType.EXECUTION_DEPT,
        ActorType.CONTROL_LAYER,
    },
    PermissionAction.RESET_KILL_SWITCH: {ActorType.OWNER},
    PermissionAction.CLOSE_ALL_POSITIONS: {ActorType.OWNER},
    PermissionAction.APPROVE_OWN_WORK: set(),  # Nobody — not even Owner bypassing dual review in pipeline
}


class PermissionDeniedError(PermissionError):
    """Raised when an actor attempts an action forbidden by the firm permission matrix."""


def check_permission(actor: ActorType, action: PermissionAction) -> bool:
    return actor in PERMISSION_MATRIX.get(action, set())


def require_permission(actor: ActorType, action: PermissionAction) -> None:
    if not check_permission(actor, action):
        raise PermissionDeniedError(
            f"Permission denied: actor '{actor.value}' cannot perform '{action.value}'."
        )
