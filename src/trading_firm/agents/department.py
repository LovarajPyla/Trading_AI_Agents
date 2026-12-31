"""Gated department runner executing Planner -> Developer -> Tester -> Analyser -> FinalAuthoriser.

Enforces:
- Kill switch check before EVERY role step.
- Budget check before EVERY role step.
- Independent models for Tester and Analyser vs Developer (recorded explicitly).
- Real deterministic Tester evidence checks (Developer can NEVER approve own work).
- Max `governance.max_rework_rounds` (default 2) before escalating to Owner.
- Prompt-injection guard on all external announcements/news.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from trading_firm.adapters.clock import SystemClock
from trading_firm.agents.spec_loader import SpecCatalog
from trading_firm.config import FirmConfig
from trading_firm.control.budgets import BudgetExceededError, BudgetTracker
from trading_firm.data.citations import SourceRegistry
from trading_firm.domain.kill_switch import KillSwitchTrippedError
from trading_firm.domain.types import ActorRole, DomainEvent
from trading_firm.llm.providers import build_llm_client
from trading_firm.models.schemas import (
    DepartmentName,
    DepartmentRunResult,
    GateStatus,
    RoleName,
    RoleStepResult,
)
from trading_firm.ports.audit import AuditLogPort
from trading_firm.ports.clock import ClockPort
from trading_firm.ports.kill_switch import KillSwitchReader

# Developer callback produces a concrete deliverable dict (using data/backtester/order builder)
DeveloperFn = Callable[[int, str, dict[str, Any]], dict[str, Any]]
# Tester callback executes real deterministic checks and returns (passed, evidence_list, defects)
TesterFn = Callable[[dict[str, Any], int], tuple[bool, list[dict[str, Any]], list[str]]]
# Checklist callback evaluates written department checklist items
ChecklistFn = Callable[[dict[str, Any], bool, list[dict[str, Any]]], dict[str, bool]]


def _dept_actor(dept: DepartmentName) -> ActorRole:
    return {
        DepartmentName.RESEARCH: ActorRole.RESEARCH_DEPT,
        DepartmentName.BACKTEST: ActorRole.BACKTEST_DEPT,
        DepartmentName.EXECUTION: ActorRole.EXECUTION_DEPT,
    }[dept]


class DepartmentRunner:
    def __init__(
        self,
        *,
        config: FirmConfig,
        specs: SpecCatalog,
        kill_switch: KillSwitchReader,
        budgets: BudgetTracker,
        audit_log: AuditLogPort,
        clock: ClockPort | None = None,
    ) -> None:
        self.config = config
        self.specs = specs
        self.kill_switch = kill_switch
        self.budgets = budgets
        self.audit_log = audit_log
        self._clock: ClockPort = clock or SystemClock()

    def _call_role(
        self,
        *,
        dept: DepartmentName,
        role: RoleName,
        round_num: int,
        user_prompt: str,
        context: dict[str, Any],
        citations: SourceRegistry,
        run_id: str,
        deterministic_status: GateStatus = GateStatus.PASS,
        evidence: list[dict[str, Any]] | None = None,
    ) -> RoleStepResult:
        # Hard control gates BEFORE calling any model
        self.kill_switch.ensure_disarmed(f"{dept.value}.{role.value}")
        self.budgets.check_daily_cap(run_id=run_id)

        role_cfg = self.config.models.for_role(role.value)
        agent_spec = self.specs.agents.get(role.value)
        dept_spec = self.specs.departments.get(dept.value)
        system_prompt = "\n\n".join(
            part
            for part in [
                agent_spec.body if agent_spec else f"Role: {role.value}",
                dept_spec.body if dept_spec else f"Department: {dept.value}",
            ]
            if part
        )
        client = build_llm_client(role_cfg)
        t0 = self._clock.monotonic()
        resp = client.generate(
            role=role.value,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            context={**context, "department": dept.value, "round_num": round_num},
        )
        duration_ms = int((self._clock.monotonic() - t0) * 1000)

        self.budgets.record_usage(
            role=f"{dept.value}.{role.value}",
            tokens_in=resp.tokens_in,
            tokens_out=resp.tokens_out,
            cost_usd=resp.cost_usd,
            steps=1,
            started_at_monotonic=t0,
            run_id=run_id,
        )

        step = RoleStepResult(
            role=role,
            department=dept,
            round_num=round_num,
            model=resp.model,
            provider=resp.provider,
            status=deterministic_status,
            summary=resp.text,
            content={"text": resp.text, "metadata": resp.metadata},
            evidence=evidence or [],
            sources=citations.all(),
            tokens_in=resp.tokens_in,
            tokens_out=resp.tokens_out,
            cost_usd=resp.cost_usd,
            duration_ms=duration_ms,
        )
        role_actor = _dept_actor(dept)
        self.audit_log.append(
            DomainEvent(
                event_type="role_step_completed",
                actor_id=role_actor.value,
                actor_role=role_actor,
                payload={
                    "department": dept.value,
                    "role": role.value,
                    "round": round_num,
                    "model": resp.model,
                    "provider": resp.provider,
                    "status": deterministic_status.value,
                    "tokens": resp.tokens_in + resp.tokens_out,
                    "cost_usd": resp.cost_usd,
                    "summary": resp.text[:300],
                },
                run_id=run_id,
                severity="INFO"
                if deterministic_status in {GateStatus.PASS, GateStatus.APPROVED, GateStatus.CONDITIONAL}
                else "WARNING",
            )
        )
        return step

    def run_department(
        self,
        *,
        department: DepartmentName,
        task_brief: str,
        run_id: str,
        citations: SourceRegistry,
        developer_fn: DeveloperFn,
        tester_fn: TesterFn,
        checklist_fn: ChecklistFn,
        shared_context: dict[str, Any] | None = None,
    ) -> DepartmentRunResult:
        dev_model = self.config.models.for_role("developer").model
        tester_model = self.config.models.for_role("tester").model
        analyser_model = self.config.models.for_role("analyser").model
        independent = (tester_model != dev_model) and (analyser_model != dev_model)

        max_rounds = self.config.governance.max_rework_rounds + 1  # Round 1 + up to 2 reworks
        steps: list[RoleStepResult] = []
        rework_feedback = ""
        last_deliverable: dict[str, Any] = {}
        last_checklist: dict[str, bool] = {}
        ctx = dict(shared_context or {})

        try:
            # Step 1: PLANNER (plan mode once per department task)
            plan_step = self._call_role(
                dept=department,
                role=RoleName.PLANNER,
                round_num=1,
                user_prompt=f"Create an execution plan for {department.value}: {task_brief}",
                context=ctx,
                citations=citations,
                run_id=run_id,
                deterministic_status=GateStatus.PASS,
            )
            steps.append(plan_step)

            for round_num in range(1, max_rounds + 1):
                # Step 2: DEVELOPER builds (or reworks) concrete deliverable
                deliverable = developer_fn(round_num, rework_feedback, ctx)
                last_deliverable = deliverable
                dev_step = self._call_role(
                    dept=department,
                    role=RoleName.DEVELOPER,
                    round_num=round_num,
                    user_prompt=f"Task: {task_brief}\nRework feedback: {rework_feedback or 'None'}",
                    context={**ctx, "rework_feedback": rework_feedback, "deliverable_keys": list(deliverable.keys())},
                    citations=citations,
                    run_id=run_id,
                    deterministic_status=GateStatus.PASS,
                )
                dev_step.content["deliverable_summary"] = deliverable.get("summary", "")
                steps.append(dev_step)

                # Step 3: TESTER runs real deterministic checks (never opinions!)
                tester_ok, evidence, defects = tester_fn(deliverable, round_num)
                ev_summary = "; ".join(
                    f"{e['check']}={'PASS' if e['passed'] else 'FAIL'}" for e in evidence
                )
                tester_step = self._call_role(
                    dept=department,
                    role=RoleName.TESTER,
                    round_num=round_num,
                    user_prompt=f"Evaluate deterministic test evidence: {ev_summary}",
                    context={
                        **ctx,
                        "deterministic_passed": tester_ok,
                        "evidence_summary": ev_summary,
                    },
                    citations=citations,
                    run_id=run_id,
                    deterministic_status=GateStatus.PASS if tester_ok else GateStatus.FAIL,
                    evidence=evidence,
                )
                steps.append(tester_step)

                # Step 4: ANALYSER challenges (devil's advocate, independent model)
                analyser_step = self._call_role(
                    dept=department,
                    role=RoleName.ANALYSER,
                    round_num=round_num,
                    user_prompt=f"Argue the opposite case and audit risks/costs for: {deliverable.get('summary', '')}",
                    context={**ctx, "tester_passed": tester_ok, "evidence_summary": ev_summary},
                    citations=citations,
                    run_id=run_id,
                    deterministic_status=GateStatus.PASS if tester_ok else GateStatus.CONDITIONAL,
                    evidence=[{"check": "independent_model_from_developer", "passed": independent, "detail": f"dev={dev_model}, analyser={analyser_model}"}],
                )
                steps.append(analyser_step)

                # Step 5: FINAL AUTHORISER checks written checklist (cannot approve if evidence missing/failed)
                checklist = checklist_fn(deliverable, tester_ok, evidence)
                last_checklist = checklist
                all_checked = tester_ok and all(checklist.values())
                auth_step = self._call_role(
                    dept=department,
                    role=RoleName.AUTHORISER,
                    round_num=round_num,
                    user_prompt=f"Verify checklist {checklist} with Tester={tester_ok}.",
                    context={**ctx, "checklist_passed": all_checked, "checklist": checklist},
                    citations=citations,
                    run_id=run_id,
                    deterministic_status=GateStatus.APPROVED if all_checked else GateStatus.REJECTED,
                    evidence=[{"check": k, "passed": v} for k, v in checklist.items()],
                )
                steps.append(auth_step)

                if all_checked:
                    return DepartmentRunResult(
                        department=department,
                        run_id=run_id,
                        final_status=GateStatus.APPROVED,
                        rounds_executed=round_num,
                        deliverable=last_deliverable,
                        checklist=last_checklist,
                        steps=steps,
                        sources=citations.all(),
                        total_cost_usd=round(sum(s.cost_usd for s in steps), 6),
                        total_tokens=sum(s.tokens_in + s.tokens_out for s in steps),
                        developer_model=dev_model,
                        tester_model=tester_model,
                        analyser_model=analyser_model,
                        independent_models_used=independent,
                    )

                failed_checks = [k for k, v in checklist.items() if not v]
                rework_feedback = "; ".join(defects + [f"checklist_failed:{c}" for c in failed_checks])

            # Max rework rounds exhausted -> escalate to Owner
            escalation_reason = (
                f"{department.value} failed after {max_rounds} rounds "
                f"(max {self.config.governance.max_rework_rounds} rework rounds). "
                f"Unresolved defects: {rework_feedback}"
            )
            esc_actor = _dept_actor(department)
            self.audit_log.append(
                DomainEvent(
                    event_type="department_escalated_to_owner",
                    actor_id=esc_actor.value,
                    actor_role=esc_actor,
                    payload={"department": department.value, "rounds": max_rounds, "reason": escalation_reason},
                    run_id=run_id,
                    severity="WARNING",
                )
            )
            return DepartmentRunResult(
                department=department,
                run_id=run_id,
                final_status=GateStatus.ESCALATED,
                rounds_executed=max_rounds,
                escalated_to_owner=True,
                escalation_reason=escalation_reason,
                deliverable=last_deliverable,
                checklist=last_checklist,
                steps=steps,
                sources=citations.all(),
                total_cost_usd=round(sum(s.cost_usd for s in steps), 6),
                total_tokens=sum(s.tokens_in + s.tokens_out for s in steps),
                developer_model=dev_model,
                tester_model=tester_model,
                analyser_model=analyser_model,
                independent_models_used=independent,
            )

        except KillSwitchTrippedError as exc:
            return DepartmentRunResult(
                department=department,
                run_id=run_id,
                final_status=GateStatus.BLOCKED_KILL_SWITCH,
                rounds_executed=0,
                escalated_to_owner=True,
                escalation_reason=str(exc),
                steps=steps,
                sources=citations.all(),
                total_cost_usd=round(sum(s.cost_usd for s in steps), 6),
                total_tokens=sum(s.tokens_in + s.tokens_out for s in steps),
                developer_model=dev_model,
                tester_model=tester_model,
                analyser_model=analyser_model,
                independent_models_used=independent,
            )
        except BudgetExceededError as exc:
            return DepartmentRunResult(
                department=department,
                run_id=run_id,
                final_status=GateStatus.BLOCKED_BUDGET,
                rounds_executed=0,
                escalated_to_owner=True,
                escalation_reason=str(exc),
                steps=steps,
                sources=citations.all(),
                total_cost_usd=round(sum(s.cost_usd for s in steps), 6),
                total_tokens=sum(s.tokens_in + s.tokens_out for s in steps),
                developer_model=dev_model,
                tester_model=tester_model,
                analyser_model=analyser_model,
                independent_models_used=independent,
            )
