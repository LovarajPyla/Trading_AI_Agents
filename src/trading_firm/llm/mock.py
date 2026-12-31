"""Deterministic zero-key mock LLM adapter producing grounded, evidence-referencing role responses."""

from __future__ import annotations

from typing import Any

from trading_firm.config import RoleModelConfig
from trading_firm.llm.base import LLMResponse


class MockLLMClient:
    def __init__(self, role_cfg: RoleModelConfig) -> None:
        self.role_cfg = role_cfg

    def _estimate_cost(self, tokens_in: int, tokens_out: int) -> float:
        return round(
            (tokens_in / 1000.0) * self.role_cfg.cost_per_1k_input_usd
            + (tokens_out / 1000.0) * self.role_cfg.cost_per_1k_output_usd,
            6,
        )

    def generate(
        self,
        *,
        role: str,
        system_prompt: str,
        user_prompt: str,
        context: dict[str, Any] | None = None,
    ) -> LLMResponse:
        ctx = context or {}
        dept = ctx.get("department", "firm")
        round_num = int(ctx.get("round_num", 1))
        evidence_summary = ctx.get("evidence_summary", "")

        if role == "ceo":
            goal = ctx.get("goal", "Daily NIFTY 100 momentum review")
            text = (
                f"Executive Plan for goal '{goal}': dispatch Research -> Backtesting -> Execution "
                "sequentially under strict risk limits. Hold NO broker keys; route all proposed orders "
                "to the Owner Approval Screen. Enforce cross-model Tester/Analyser independence and daily "
                "spend cap."
            )
        elif role == "planner":
            text = (
                f"[{dept.upper()} PLAN | Round {round_num}] Scope: execute department checklist using "
                f"TradingAgents-style Markdown skill specs. Acceptance criteria: numbered source citations, "
                f"deterministic Tester verification, opposing-case Analyser review, and Final Authoriser "
                f"checklist sign-off."
            )
        elif role == "developer":
            if ctx.get("rework_feedback"):
                text = (
                    f"[{dept.upper()} DELIVERABLE | Rework Round {round_num}] Resolved prior Tester/Analyser "
                    f"defects: {ctx['rework_feedback']}. Updated specification with exact entry/exit rules, "
                    f"explicit cost assumptions, and numbered source citations."
                )
            else:
                text = (
                    f"[{dept.upper()} DELIVERABLE | Round {round_num}] Built complete {dept} package "
                    f"with exact NIFTY 100 PIT universe rules, EWMA 12% volatility target, 15% no-trade band, "
                    f"and numbered citations."
                )
        elif role == "tester":
            passed = bool(ctx.get("deterministic_passed", True))
            verdict = "PASS" if passed else "FAIL"
            text = (
                f"[{dept.upper()} TESTER ({self.role_cfg.model}) | {verdict}] Verified deterministic "
                f"checks: {evidence_summary or 'all checks executed'}."
            )
        elif role == "analyser":
            dept_note = {
                "research": (
                    "Opposite case: cross-sectional momentum suffers sharp crash risk during rapid "
                    "V-shaped market reversals and crowding in high-beta winners. Counterparty: late "
                    "underreacting investors and forced index rebalancers. Ensure veto never adds risk."
                ),
                "backtest": (
                    "Cost & overfitting critique: deducted STT (0.1% delivery buy+sell), NSE txn fee, "
                    "SEBI fee, stamp duty (0.015% buy), 18% GST, and 10 bps slippage. Verify unseen holdout "
                    "independently — do NOT re-tune parameters after seeing holdout results. Watch for LLM "
                    "training-cutoff memorization; forward paper trading (3+ months) remains the true gate."
                ),
                "execution": (
                    "Execution critique: review slippage vs 10 bps budget, check gap-down open risk on "
                    "approved limit orders, confirm zero duplicate keys and full position reconciliation "
                    "against the paper broker ledger. Owner remains final live approver."
                ),
            }.get(dept, "Challenge assumptions and verify two concrete failure modes.")
            text = f"[{dept.upper()} ANALYSER ({self.role_cfg.model}) | Devil's Advocate] {dept_note}"
        elif role == "authoriser":
            approved = bool(ctx.get("checklist_passed", True))
            decision = "APPROVED" if approved else "REJECTED"
            text = (
                f"[{dept.upper()} FINAL AUTHORISER ({self.role_cfg.model}) | {decision}] "
                f"Checked every mandatory checklist item with recorded Tester evidence and Analyser critique."
            )
        else:
            text = f"[{role}] Processed request."

        tokens_in = max(60, len(system_prompt + user_prompt) // 6)
        tokens_out = max(40, len(text) // 4)
        return LLMResponse(
            text=text,
            model=self.role_cfg.model,
            provider="mock",
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=self._estimate_cost(tokens_in, tokens_out),
            metadata={"simulated": True},
        )
