"""CEO Agent — Executive orchestrator sitting BELOW the Owner kill switch and holding NO broker keys."""

from __future__ import annotations

from typing import Any

from trading_firm.agents.spec_loader import SpecCatalog
from trading_firm.config import FirmConfig
from trading_firm.control.budgets import BudgetTracker
from trading_firm.data.citations import SourceRegistry
from trading_firm.domain.types import ActorRole, AuthenticatedActor, DomainEvent
from trading_firm.llm.providers import build_llm_client
from trading_firm.models.schemas import (
    ApprovalItem,
    BacktestReport,
    DepartmentRunResult,
)
from trading_firm.ports.audit import AuditLogPort
from trading_firm.ports.kill_switch import KillSwitchReader, KillSwitchTrigger


class CEOAgent:
    """Translates Owner goals into department briefs, monitors budgets, and compiles the daily report.

    Holds ONLY KillSwitchReader (+ optional Trigger with CEO actor token) — NEVER KillSwitchReset or BrokerPort.
    """

    def __init__(
        self,
        *,
        config: FirmConfig,
        specs: SpecCatalog,
        kill_switch: KillSwitchReader,
        budgets: BudgetTracker,
        audit_log: AuditLogPort,
        kill_switch_trigger: KillSwitchTrigger | None = None,
        ceo_actor: AuthenticatedActor | None = None,
    ) -> None:
        self.config = config
        self.specs = specs
        self.kill_switch = kill_switch
        self._kill_switch_trigger = kill_switch_trigger
        self._ceo_actor = ceo_actor
        self.budgets = budgets
        self.audit_log = audit_log
        # Intentionally holds NO broker adapter, NO broker credentials, and NO KillSwitchReset!

    def plan_cycle(self, goal: str, run_id: str) -> dict[str, Any]:
        self.kill_switch.ensure_disarmed("ceo.plan_cycle")
        self.budgets.check_daily_cap(run_id=run_id)

        role_cfg = self.config.models.for_role("ceo")
        spec = self.specs.agents.get("ceo")
        client = build_llm_client(role_cfg)
        resp = client.generate(
            role="ceo",
            system_prompt=spec.body if spec else "CEO Agent",
            user_prompt=f"Owner goal: {goal}",
            context={"goal": goal},
        )
        self.budgets.record_usage(
            role="ceo",
            tokens_in=resp.tokens_in,
            tokens_out=resp.tokens_out,
            cost_usd=resp.cost_usd,
            steps=1,
            run_id=run_id,
        )
        plan = {
            "goal": goal,
            "executive_summary": resp.text,
            "model": resp.model,
            "provider": resp.provider,
            "cost_usd": resp.cost_usd,
            "tokens": resp.tokens_in + resp.tokens_out,
            "dispatch_order": ["research", "backtest", "execution"],
        }
        self.audit_log.append(
            DomainEvent(
                event_type="ceo_cycle_planned",
                actor_id="ceo",
                actor_role=ActorRole.CEO,
                payload={"goal": goal, "model": resp.model, "summary": resp.text[:300]},
                run_id=run_id,
            )
        )
        return plan

    def trigger_emergency_stop(self, reason: str, run_id: str | None = None) -> None:
        """CEO can TRIGGER the kill switch, but can NEVER reset it."""
        if self._kill_switch_trigger is None or self._ceo_actor is None:
            raise PermissionError("CEO kill-switch trigger capability not wired")
        self._kill_switch_trigger.trigger(self._ceo_actor, reason, source="ceo", run_id=run_id)

    def compose_daily_report(
        self,
        *,
        goal: str,
        run_id: str,
        status: str,
        research: DepartmentRunResult | None,
        backtest: DepartmentRunResult | None,
        execution: DepartmentRunResult | None,
        report: BacktestReport | None,
        approvals: list[ApprovalItem],
        escalations: list[str],
        citations: SourceRegistry,
    ) -> str:
        lines = [
            f"# Daily Executive Briefing — {self.config.firm.name}",
            f"- **Cycle ID**: `{run_id}`",
            f"- **Goal**: {goal}",
            f"- **Status**: `{status}`",
            f"- **Mode**: `{self.config.firm.mode.upper()}` (no real money; Owner approves every order)",
            f"- **Kill Switch**: `{'ARMED' if self.kill_switch.is_armed() else 'DISARMED'}`",
            "",
            "## Department Gate Summary",
        ]
        for label, dr in [("Research", research), ("Backtesting", backtest), ("Execution", execution)]:
            if dr is None:
                lines.append(f"- **{label}**: not executed")
            else:
                ind_tag = "independent models" if dr.independent_models_used else "shared model"
                lines.append(
                    f"- **{label}**: `{dr.final_status.value}` ({dr.rounds_executed} round(s), {ind_tag}, cost `${dr.total_cost_usd:.4f}`)"
                )

        if report is not None:
            f = report.full_period
            h = report.unseen_holdout
            lines.extend(
                [
                    "",
                    "## Backtest & Unseen Holdout Snapshot (After Indian Costs)",
                    f"- **Full Period** ({f.start_date} → {f.end_date}): Return `{f.total_return_pct:+.2f}%` vs Benchmark `{f.benchmark_return_pct:+.2f}%` | Sharpe `{f.sharpe_ratio:.2f}` | Max DD `{f.max_drawdown_pct:.2f}%` | Costs `INR {f.total_costs_inr:,.0f}`",
                    f"- **Unseen Holdout** ({h.start_date} → {h.end_date}): Return `{h.total_return_pct:+.2f}%` vs Benchmark `{h.benchmark_return_pct:+.2f}%` | Sharpe `{h.sharpe_ratio:.2f}` | Max DD `{h.max_drawdown_pct:.2f}%`",
                    f"- **Checks**: Determinism=`{report.determinism_passed}` | Future-Invariance=`{report.future_invariance_passed}` | PIT Membership=`{report.pit_membership_used}` | Checksum=`{report.checksum}`",
                    f"- **Regime Sizing**: EWMA Vol `{report.latest_ewma_vol_pct:.2f}%` (target `{self.config.strategy.ewma_vol_target_pct:.1f}%`) | Vetoed symbols: `{', '.join(report.vetoed_symbols) or 'none'}`",
                ]
            )

        if escalations:
            lines.extend(["", "## Escalations Requiring Owner Attention"])
            for e in escalations:
                lines.append(f"- {e}")

        lines.extend(["", f"## Proposed Orders Pending Owner Approval ({len(approvals)})"])
        if not approvals:
            lines.append("- None")
        else:
            for a in approvals:
                lines.append(f"- `{a.approval_id}` [{a.status}] **{a.title}** — {a.reason}")

        lines.extend(["", "## " + citations.format_footer()])
        return "\n".join(lines)
