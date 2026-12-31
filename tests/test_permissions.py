"""Verify PDF Part 2 permission matrix."""

import pytest

from trading_firm.models.permissions import (
    PermissionAction,
    PermissionDeniedError,
    check_permission,
    require_permission,
)
from trading_firm.models.schemas import ActorType


def test_only_owner_can_approve_orders_reset_kill_switch_and_change_limits() -> None:
    for action in (
        PermissionAction.APPROVE_ORDERS,
        PermissionAction.CHANGE_RISK_LIMITS,
        PermissionAction.DEPLOY_CODE,
        PermissionAction.RESET_KILL_SWITCH,
        PermissionAction.CLOSE_ALL_POSITIONS,
    ):
        assert check_permission(ActorType.OWNER, action) is True
        for non_owner in (
            ActorType.CEO,
            ActorType.RESEARCH_DEPT,
            ActorType.BACKTEST_DEPT,
            ActorType.EXECUTION_DEPT,
        ):
            assert check_permission(non_owner, action) is False
            with pytest.raises(PermissionDeniedError):
                require_permission(non_owner, action)


def test_ceo_and_departments_can_trigger_kill_switch_but_not_reset() -> None:
    for actor in (
        ActorType.OWNER,
        ActorType.CEO,
        ActorType.RESEARCH_DEPT,
        ActorType.BACKTEST_DEPT,
        ActorType.EXECUTION_DEPT,
    ):
        assert check_permission(actor, PermissionAction.TRIGGER_KILL_SWITCH) is True
    assert check_permission(ActorType.CEO, PermissionAction.ASSIGN_TASKS) is True
    assert check_permission(ActorType.RESEARCH_DEPT, PermissionAction.ASSIGN_TASKS) is False
    assert check_permission(ActorType.RESEARCH_DEPT, PermissionAction.PROPOSE_ORDERS) is False
    assert check_permission(ActorType.EXECUTION_DEPT, PermissionAction.PROPOSE_ORDERS) is True


def test_nobody_can_approve_own_work() -> None:
    for actor in ActorType:
        assert check_permission(actor, PermissionAction.APPROVE_OWN_WORK) is False
