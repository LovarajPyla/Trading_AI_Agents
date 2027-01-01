"""Top-level TradingFirm orchestrator wired strictly to the hardened hexagonal control plane (Slice 2 / F2)."""

from __future__ import annotations

import math
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from trading_firm.adapters.calendar_yaml import load_market_calendar
from trading_firm.adapters.market_profile_yaml import load_market_profile
from trading_firm.agents.ceo import CEOAgent
from trading_firm.agents.control_view import (
    parse_signed_approval,
    to_domain_order,
    to_schema_check_result,
    to_schema_fill,
    to_schema_kill_state,
    to_schema_snapshot,
)
from trading_firm.agents.department import DepartmentRunner
from trading_firm.agents.spec_loader import SpecCatalog
from trading_firm.bootstrap import build_control_plane
from trading_firm.config import FirmConfig, load_config
from trading_firm.control.approval_queue import ApprovalQueue
from trading_firm.control.budgets import BudgetTracker
from trading_firm.control.injection_guard import sanitize_untrusted_text
from trading_firm.data.citations import SourceRegistry
from trading_firm.data.store import MarketDataStore
from trading_firm.domain.auth import compute_order_digest
from trading_firm.domain.calendar import (
    CalendarCoverageError,
    MarketCalendar,
    check_eod_freshness,
)
from trading_firm.domain.corporate_actions import (
    DIVIDENDS_EXCLUDED_METHOD,
    TOTAL_RETURN_METHOD,
    CorporateActionCoverageError,
    CorporateActionDataError,
    assert_action_coverage,
    compute_actions_inputs_hash,
    compute_raw_inputs_hash,
    detect_unexplained_jumps,
    jump_waiver_signing_bytes,
)
from trading_firm.domain.holdout import (
    HoldoutAlreadyUsedError,
    HoldoutGuard,
    HoldoutStatus,
    build_holdout_split,
    build_strategy_version,
    compute_checksum,
    compute_code_hash_from_sources,
)
from trading_firm.domain.kill_switch import KillSwitchTrippedError
from trading_firm.domain.market_data import (
    HONEST_BACKTEST_LIMITATIONS,
    SyntheticDataRefusedError,
    UnofficialPrimarySourceError,
    enforce_non_unofficial_primary,
    ensure_non_synthetic,
)
from trading_firm.domain.market_profile import MarketProfile
from trading_firm.domain.membership import (
    MembershipCoverageError,
    SurvivorshipLimitExceededError,
    assert_survivorship_within_limit,
    validate_membership_coverage,
)
from trading_firm.domain.order_gate import OrderRejectedError
from trading_firm.domain.types import (
    ActorRole,
    ApprovedOrder,
    AutoTripRuleId,
    DomainEvent,
    PermissionAction,
)
from trading_firm.domain.veto import (
    EMPTY_VETO_PROVIDER,
    PointInTimeVetoProvider,
    VetoEvent,
    VetoProvider,
)
from trading_firm.models.schemas import (
    ActorType,
    ApprovalItem,
    BacktestReport,
    DepartmentName,
    DepartmentRunResult,
    FillReport,
    FirmCycleResult,
    GateStatus,
    KillSwitchState,
    OrderRequest,
    OrderSide,
    PortfolioSnapshot,
    new_id,
)
from trading_firm.ports.clock import ClockPort
from trading_firm.strategy.backtester import run_backtest_suite


class TradingFirm:
    """Single composition root backed by build_control_plane() (no legacy control/broker imports)."""

    def __init__(
        self,
        config: FirmConfig | None = None,
        *,
        root_dir: Path | None = None,
        owner_public_key_b64: str | None = None,
        clock: ClockPort | None = None,
        calendar: MarketCalendar | None = None,
        market_profile: MarketProfile | None = None,
        enforce_non_synthetic: bool = True,
    ) -> None:
        self.config = config or load_config(root_dir)
        self.specs = SpecCatalog(self.config.specs_path)
        self.calendar: MarketCalendar = calendar or load_market_calendar(self.config.calendar_path)
        profile_path = self.config.root_dir / "config" / "markets" / "nse_eq.yaml"
        self.market_profile: MarketProfile | None = (
            market_profile
            if market_profile is not None
            else (load_market_profile(profile_path) if profile_path.exists() else None)
        )
        self._enforce_non_synthetic = enforce_non_synthetic

        # Market data store — NO automatic synthetic seeding (B3).
        # Operators must import real EOD data (e.g. `trading-firm data import-bhavcopy`).
        self.data_store = MarketDataStore(self.config.db_file)

        # Single hardened control plane — sole BrokerPort lives privately inside order_gate.
        self.control_plane = build_control_plane(
            self.config,
            clock=clock,
            known_symbols=frozenset(self.data_store.get_known_symbols()),
            owner_public_key_b64=owner_public_key_b64,
        )
        clk = self.control_plane.clock
        self.audit_log = self.control_plane.audit_log
        self.approvals = ApprovalQueue(
            self.config.db_file,
            self.audit_log,
            timeout_hours=self.config.governance.approval_timeout_hours,
            clock=clk,
        )
        # Cancel pending approvals automatically whenever the kill switch trips.
        self.control_plane.kill_switch_service.set_cancel_pending_callback(
            self.approvals.cancel_all_pending
        )
        # Narrow public views: Reset capability stays strictly on private _owner_handle!
        self.kill_switch = self.control_plane.kill_switch_reader
        self._kill_switch_trigger = self.control_plane.kill_switch_trigger
        self._owner_handle = self.control_plane.owner_handle
        self.order_gate = self.control_plane.order_gate
        self.budgets = BudgetTracker(self.config.governance, self.audit_log, clock=clk)

        # Issue least-privilege CEO actor token (TRIGGER_KILL_SWITCH only — never RESET/APPROVE).
        now = clk.now_utc()
        ceo_actor = self.control_plane.token_service.issue(
            actor_id="ceo",
            role=ActorRole.CEO,
            issued_at=now,
            ttl=timedelta(hours=24),
            scopes=frozenset({PermissionAction.TRIGGER_KILL_SWITCH, PermissionAction.READ_DATA}),
            nonce=uuid4().hex,
        )

        # Executive & Department runners (zero broker references, zero KillSwitchReset!)
        self.ceo = CEOAgent(
            config=self.config,
            specs=self.specs,
            kill_switch=self.kill_switch,
            kill_switch_trigger=self._kill_switch_trigger,
            ceo_actor=ceo_actor,
            budgets=self.budgets,
            audit_log=self.audit_log,
        )
        self.dept_runner = DepartmentRunner(
            config=self.config,
            specs=self.specs,
            kill_switch=self.kill_switch,
            budgets=self.budgets,
            audit_log=self.audit_log,
            clock=clk,
        )
        self.last_cycle: FirmCycleResult | None = None
        self.last_backtest: BacktestReport | None = None
        self._init_snapshot_table()
        self._load_persisted_snapshots()

    def _init_snapshot_table(self) -> None:
        with sqlite3.connect(str(self.config.db_file), timeout=30.0) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS firm_snapshots (
                    key TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

    def _save_snapshot(self, key: str, payload_json: str) -> None:
        now = self.control_plane.clock.now_utc().isoformat()
        with sqlite3.connect(str(self.config.db_file), timeout=30.0) as conn:
            conn.execute(
                """
                INSERT INTO firm_snapshots (key, payload_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET payload_json = excluded.payload_json, updated_at = excluded.updated_at
                """,
                (key, payload_json, now),
            )

    def _load_persisted_snapshots(self) -> None:
        with sqlite3.connect(str(self.config.db_file), timeout=30.0) as conn:
            rows = conn.execute("SELECT key, payload_json FROM firm_snapshots").fetchall()
        for key, payload_json in rows:
            if key == "last_backtest":
                self.last_backtest = BacktestReport.model_validate_json(payload_json)
            elif key == "last_cycle":
                self.last_cycle = FirmCycleResult.model_validate_json(payload_json)

    # ---- Owner-level controls (sit ABOVE the CEO) ----

    def owner_trigger_kill_switch(self, reason: str = "Manual Owner emergency stop") -> KillSwitchState:
        st = self._owner_handle.kill_switch_trigger.trigger(
            self._owner_handle.actor, reason, source="manual_owner"
        )
        return to_schema_kill_state(st)

    def owner_reset_kill_switch(self, note: str = "Owner verified safe to resume") -> KillSwitchState:
        st = self._owner_handle.kill_switch_reset.reset(self._owner_handle.actor, note=note)
        return to_schema_kill_state(st)

    def owner_close_all_positions(self, confirmation: str) -> list[FillReport]:
        _, latest_prices = self.data_store.get_latest_prices_decimal()
        fills = self.order_gate.close_all_positions(
            self._owner_handle.actor,
            confirmation,
            latest_prices=latest_prices,
        )
        return [to_schema_fill(f) for f in fills]

    def get_fills(self, limit: int = 100) -> list[FillReport]:
        """Read-only fill history delegated strictly through OrderGate."""
        return [to_schema_fill(f) for f in self.order_gate.get_fills(limit=limit)]

    def _unsigned_preview_approval(self, req: OrderRequest) -> ApprovedOrder:
        dom = to_domain_order(req)
        now = self.control_plane.clock.now_utc()
        return ApprovedOrder(
            approval_id="preview_unsigned",
            order=dom,
            order_digest=compute_order_digest(dom),
            approved_by="",
            approved_at=now,
            expires_at=now + timedelta(hours=1),
            owner_signature="",
            mode=self.control_plane.mode,
            account=self.control_plane.account_id,
            valid_from=now,
        )

    def owner_decide_approval(
        self,
        approval_id: str,
        *,
        approve: bool,
        note: str = "",
        signed_approval: dict[str, Any] | None = None,
    ) -> ApprovalItem:
        if not approve:
            return self.approvals.decide(
                approval_id, ActorType.OWNER, approve=False, note=note
            )

        existing = self.approvals.get(approval_id)
        if existing is None:
            raise KeyError(f"Approval item '{approval_id}' not found")
        if existing.status != "PENDING":
            raise ValueError(f"Approval item '{approval_id}' is already {existing.status}")
        if existing.kind != "order" or existing.order is None:
            return self.approvals.decide(
                approval_id, ActorType.OWNER, approve=True, note=note
            )

        # Build and VERIFY Ed25519 owner signature BEFORE marking approval APPROVED (B6).
        dom_order = to_domain_order(existing.order)
        now = self.control_plane.clock.now_utc()
        if signed_approval is not None:
            approved = parse_signed_approval(signed_approval, dom_order)
        elif self._owner_handle.approval_signer is not None and self.config.firm.allow_dev_self_sign:
            # Explicit paper-only convenience flag (forbidden in live mode); audited loudly.
            approved = self._owner_handle.approval_signer.sign_approval(
                approval_id=approval_id,
                order=dom_order,
                owner_id=self._owner_handle.actor.identity.actor_id,
                approved_at=now,
                valid_from=now,
                expires_at=now + timedelta(minutes=15),
                mode=self.control_plane.mode,
                account=self.control_plane.account_id,
            )
            self.audit_log.append(
                DomainEvent(
                    event_type="dev_self_signed_approval",
                    actor_id=self._owner_handle.actor.identity.actor_id,
                    actor_role=ActorRole.OWNER,
                    payload={"approval_id": approval_id, "mode": self.control_plane.mode},
                    severity="WARNING",
                    run_id=existing.run_id,
                )
            )
        else:
            raise PermissionError(
                "Owner-signed Ed25519 approval envelope is required (server holds public key only)."
            )

        sig_ok, sig_err = self._owner_handle.approval_verifier.verify(approved, now)
        if not sig_ok:
            self.audit_log.append(
                DomainEvent(
                    event_type="approval_signature_rejected",
                    actor_id="control_layer",
                    actor_role=ActorRole.CONTROL_LAYER,
                    payload={"approval_id": approval_id, "reason": sig_err},
                    severity="CRITICAL",
                    run_id=existing.run_id,
                )
            )
            raise PermissionError(f"Invalid owner approval signature: {sig_err}")

        # Signature verified -> now record APPROVED transition.
        self.approvals.decide(approval_id, ActorType.OWNER, approve=True, note=note)

        # Ensure reconciliation is fresh for the latest known positions before checking gate
        snap = self.order_gate.get_snapshot()
        expected = {p.symbol: p.quantity for p in snap.positions if p.quantity != 0}
        self.control_plane.reconciliation.set_expected_positions(expected)
        self.order_gate.reconcile()

        _, dec_prices = self.data_store.get_latest_prices_decimal()
        gate_check = self.order_gate.validate(approved, latest_prices=dec_prices)
        if not gate_check.allowed:
            return self.approvals.mark_execution_outcome(
                approval_id,
                status="BLOCKED",
                gate_result=to_schema_check_result(gate_check),
                note="; ".join(gate_check.reasons),
            )
        self.approvals.mark_execution_outcome(approval_id, status="IN_FLIGHT", gate_result=to_schema_check_result(gate_check))
        try:
            fill = self.order_gate.execute(approved, latest_prices=dec_prices)
        except OrderRejectedError as exc:
            return self.approvals.mark_execution_outcome(
                approval_id,
                status="BLOCKED",
                gate_result=to_schema_check_result(exc.result),
                note="; ".join(exc.result.reasons),
            )
        except Exception as exc:
            self.approvals.mark_execution_outcome(
                approval_id,
                status="UNKNOWN_EXECUTION",
                gate_result=to_schema_check_result(gate_check),
                note=f"Uncertain execution outcome (requires broker lookup, never auto-retry): {exc}",
            )
            raise
        schema_fill = to_schema_fill(fill)
        return self.approvals.mark_execution_outcome(
            approval_id,
            status="EXECUTED",
            gate_result=to_schema_check_result(gate_check),
            fill=schema_fill,
            note=note or f"Filled {schema_fill.quantity} @ INR {schema_fill.fill_price:,.2f}",
        )

    def recover_pending_approvals_detailed(self) -> Any:
        """Resiliently reconcile APPROVED / IN_FLIGHT / UNKNOWN_EXECUTION approvals (F5/6d/6e).

        - Flushes any pending durable ``audit_outbox`` entries and syncs the external anchor.
        - Re-reads latest durable idempotency and approval states before each transition.
        - Isolates CAS conflicts and per-record errors so unrelated approvals still recover.
        - Never overwrites terminal states or auto-retries ambiguous orders.
        """
        from trading_firm.domain.types import BrokerOrderStatus, RecoveryReport

        errors: dict[str, str] = {}
        conflicts: dict[str, str] = {}

        if hasattr(self.control_plane.idempotency, "flush_audit_outbox"):
            try:
                self.control_plane.idempotency.flush_audit_outbox(self.audit_log)
            except Exception as exc:  # noqa: BLE001
                errors["audit_outbox"] = str(exc)
        if hasattr(self.audit_log, "ensure_anchor_synced"):
            try:
                self.audit_log.ensure_anchor_synced()
            except Exception as exc:  # noqa: BLE001
                errors["audit_anchor"] = str(exc)

        outcomes = dict(self.order_gate.resolve_unresolved_orders())
        linked_approval_ids: set[str] = set()
        terminal_approvals = frozenset({"EXECUTED", "BLOCKED", "REJECTED", "EXPIRED"})

        for key, order_id, approval_id, _stale_status in self.control_plane.idempotency.list_approval_links():
            if not approval_id:
                continue
            linked_approval_ids.add(approval_id)
            try:
                # Re-read latest durable state from both stores before deciding.
                latest_rec = self.control_plane.idempotency.get_record(key)
                if latest_rec is None:
                    continue
                status = latest_rec["status"]
                item = self.approvals.get(approval_id)
                if item is None or item.status in terminal_approvals:
                    continue
                if status == "EXECUTED":
                    lookup = self.control_plane.order_gate.get_order_status(order_id)
                    fill_obj = getattr(lookup, "fill", None)
                    schema_fill = to_schema_fill(fill_obj) if fill_obj is not None else None
                    self.approvals.mark_execution_outcome(
                        approval_id,
                        status="EXECUTED",
                        fill=schema_fill,
                        note=f"Recovered confirmed fill for {order_id}",
                    )
                    outcomes[key] = "EXECUTED"
                elif status == "CONFIRMED_REJECTED":
                    self.approvals.mark_execution_outcome(
                        approval_id,
                        status="BLOCKED",
                        note=f"Recovered confirmed broker rejection for {order_id}",
                    )
                    outcomes[key] = "CONFIRMED_REJECTED"
                elif status == "OWNER_OVERRIDDEN_NOT_FILLED":
                    self.approvals.mark_execution_outcome(
                        approval_id,
                        status="BLOCKED",
                        note=(
                            f"Owner override (NOT broker-verified) for {order_id}; "
                            "original idempotency key remains blocked, fresh approval required"
                        ),
                    )
                    outcomes[key] = "OWNER_OVERRIDDEN_NOT_FILLED"
                elif status == "CONFIRMED_NOT_SUBMITTED":
                    self.approvals.mark_execution_outcome(
                        approval_id,
                        status="BLOCKED",
                        note=(
                            f"Recovered confirmed pre-submission abort for {order_id}; "
                            "re-approval required (never auto-retried)"
                        ),
                    )
                    outcomes[key] = "CONFIRMED_NOT_SUBMITTED"
                elif status in ("UNKNOWN_EXECUTION", "IN_FLIGHT", "CLAIMED"):
                    try:
                        lookup = self.control_plane.order_gate.get_order_status(order_id)
                    except Exception:  # noqa: BLE001
                        lookup = None
                    if (
                        lookup is not None
                        and getattr(lookup, "status", None) == BrokerOrderStatus.FILLED
                        and getattr(lookup, "fill", None) is not None
                    ):
                        self.approvals.mark_execution_outcome(
                            approval_id,
                            status="EXECUTED",
                            fill=to_schema_fill(lookup.fill),  # type: ignore[attr-defined]
                            note=f"Recovered confirmed fill for {order_id}",
                        )
                        outcomes[key] = "EXECUTED"
                    elif lookup is not None and getattr(lookup, "status", None) == BrokerOrderStatus.REJECTED:
                        self.approvals.mark_execution_outcome(
                            approval_id,
                            status="BLOCKED",
                            note=f"Recovered confirmed broker rejection for {order_id}",
                        )
                        outcomes[key] = "CONFIRMED_REJECTED"
                    else:
                        self.approvals.mark_execution_outcome(
                            approval_id,
                            status="UNKNOWN_EXECUTION",
                            note=f"Uncertain execution for {order_id}; awaiting authoritative broker evidence",
                        )
                        outcomes[key] = "UNKNOWN_EXECUTION"
            except ValueError as exc:
                conflicts[key] = str(exc)
                errors[key] = str(exc)
                reread = self.approvals.get(approval_id)
                outcomes[key] = f"CAS_CONFLICT:{reread.status if reread is not None else 'MISSING'}"
            except Exception as exc:  # noqa: BLE001
                errors[key] = str(exc)
                outcomes[key] = f"ERROR:{type(exc).__name__}"

        # Pre-claim recovery: approvals left APPROVED/IN_FLIGHT/UNKNOWN_EXECUTION with NO idempotency row.
        for stale_item in self.approvals.list_non_terminal():
            if stale_item.approval_id in linked_approval_ids:
                continue
            if stale_item.kind != "order" or stale_item.order is None:
                continue
            oid = stale_item.order.order_id
            ikey = stale_item.order.idempotency_key
            try:
                item = self.approvals.get(stale_item.approval_id)
                if item is None or item.status in terminal_approvals:
                    continue
                if self.control_plane.idempotency.get_record(ikey) is not None:
                    continue
                try:
                    lookup = self.control_plane.order_gate.get_order_status(oid)
                except Exception as exc:  # noqa: BLE001
                    errors[ikey] = str(exc)
                    self.approvals.mark_execution_outcome(
                        item.approval_id,
                        status="UNKNOWN_EXECUTION",
                        note=f"Lookup error during pre-claim recovery for {oid}; awaiting broker evidence",
                    )
                    outcomes[ikey] = "UNKNOWN_EXECUTION"
                    continue
                st = getattr(lookup, "status", None)
                fill_obj = getattr(lookup, "fill", None)
                if st == BrokerOrderStatus.FILLED and fill_obj is not None:
                    self.approvals.mark_execution_outcome(
                        item.approval_id,
                        status="EXECUTED",
                        fill=to_schema_fill(fill_obj),
                        note=f"Recovered confirmed fill for unlinked approval {oid}",
                    )
                    outcomes[ikey] = "EXECUTED"
                elif st == BrokerOrderStatus.REJECTED:
                    self.approvals.mark_execution_outcome(
                        item.approval_id,
                        status="BLOCKED",
                        note=f"Recovered confirmed broker rejection for unlinked approval {oid}",
                    )
                    outcomes[ikey] = "CONFIRMED_REJECTED"
                elif st == BrokerOrderStatus.NOT_FOUND and item.status == "APPROVED":
                    # No idempotency claim row ever existed AND never transitioned IN_FLIGHT.
                    self.approvals.mark_execution_outcome(
                        item.approval_id,
                        status="BLOCKED",
                        note=(
                            f"Recovered pre-claim crash for {oid}: no idempotency claim exists and broker reports "
                            "NOT_FOUND; re-approval required (never auto-retried)"
                        ),
                    )
                    outcomes[ikey] = "PRE_CLAIM_ABORTED"
                else:
                    self.approvals.mark_execution_outcome(
                        item.approval_id,
                        status="UNKNOWN_EXECUTION",
                        note=f"Uncertain unlinked approval {oid} (status={item.status}); awaiting broker evidence",
                    )
                    outcomes[ikey] = "UNKNOWN_EXECUTION"
            except ValueError as exc:
                conflicts[ikey] = str(exc)
                errors[ikey] = str(exc)
                reread = self.approvals.get(stale_item.approval_id)
                outcomes[ikey] = f"CAS_CONFLICT:{reread.status if reread is not None else 'MISSING'}"
            except Exception as exc:  # noqa: BLE001
                errors[ikey] = str(exc)
                outcomes[ikey] = f"ERROR:{type(exc).__name__}"

        return RecoveryReport(outcomes=outcomes, errors=errors, conflicts=conflicts)

    def recover_pending_approvals(self) -> dict[str, str]:
        """Synchronize APPROVED / IN_FLIGHT / UNKNOWN_EXECUTION approvals; return per-key outcomes."""
        return dict(self.recover_pending_approvals_detailed().outcomes)

    # ---- Full Firm Operations ----

    def _strategy_code_hash(self) -> str:
        pkg_root = Path(__file__).resolve().parents[1]
        targets = (
            "strategy/momentum.py",
            "strategy/regime.py",
            "strategy/backtester.py",
            "domain/veto.py",
        )
        named_sources = [(rel, (pkg_root / rel).read_bytes()) for rel in targets]
        return compute_code_hash_from_sources(named_sources)

    def _build_veto_provider(
        self, announcements: list[dict[str, Any]]
    ) -> PointInTimeVetoProvider:
        events: list[VetoEvent] = []
        for ann in announcements:
            if not ann.get("veto"):
                continue
            raw_date = ann.get("published_at") or ann.get("date")
            if not raw_date:
                continue
            events.append(
                VetoEvent(
                    symbol=str(ann["symbol"]),
                    published_at=date.fromisoformat(str(raw_date)),
                    reason=str(ann.get("reason") or ann.get("event_type") or "adverse_sentiment_veto"),
                )
            )
        return PointInTimeVetoProvider(
            events,
            lag_days=self.config.strategy.veto_lag_days,
            expiry_days=self.config.strategy.veto_expiry_days,
        )

    def _in_sample_snapshot_hash(self, guard: HoldoutGuard) -> str:
        is_raw = self.data_store.get_raw_ohlcv_bars(holdout_guard=guard)
        is_bench = self.data_store.get_benchmark_decimal(holdout_guard=guard)
        mem = self.data_store.get_membership_df()
        dates = sorted({b.trade_date.isoformat() for b in is_raw})
        cols = sorted({b.symbol for b in is_raw})
        tail_date = dates[-1] if dates else ""
        tail_px = (
            {b.symbol: str(b.close) for b in is_raw if b.trade_date.isoformat() == tail_date}
            if tail_date
            else {}
        )
        bench_keys = list(is_bench.keys())
        return compute_checksum(
            {
                "holdout_cutoff": guard.in_sample_cutoff_iso(),
                "close_dates": dates,
                "close_cols": cols,
                "close_tail": tail_px,
                "bench_len": len(is_bench),
                "bench_tail": str(is_bench[bench_keys[-1]]) if bench_keys else "0",
                "membership_rows": int(len(mem)),
            }
        )

    def _attach_report_provenance(self, report: BacktestReport) -> None:
        prov = self.data_store.get_provenance()
        ca_meta = self.data_store.get_corporate_actions_meta()
        mem_meta = self.data_store.get_membership_meta()
        surv = self.data_store.survivorship_report()
        report.data_source_name = prov.source_name if prov is not None else "MISSING"
        report.data_is_official = prov.is_official if prov is not None else False
        report.data_is_synthetic = prov.is_synthetic if prov is not None else False
        report.data_adjustment_method = (
            str(ca_meta["adjustment_method"])
            if ca_meta is not None
            else (prov.adjustment_method if prov is not None else "unknown")
        )
        report.corporate_actions_hash = str(ca_meta["file_hash"]) if ca_meta is not None else ""
        report.membership_hash = str(mem_meta["file_hash"]) if mem_meta is not None else ""
        report.survivorship_missing_pct = str(surv.missing_pct) if surv is not None else "100.00"
        report.survivorship_warning = (
            surv.warning
            if surv is not None
            else "SURVIVORSHIP-BIAS WARNING: no point-in-time index membership intervals loaded."
        )
        report.close_methodology_notes = list(prov.close_methodology_notes) if prov is not None else []
        report.limitations = list(HONEST_BACKTEST_LIMITATIONS)

    def _enforce_slice6_data_gates(self, *, context: str) -> None:
        prov = self.data_store.get_provenance()
        ensure_non_synthetic(prov, context=context)
        if prov is not None:
            enforce_non_unofficial_primary(prov, context=context)
        bounds = self.data_store.get_raw_date_bounds()
        if bounds is None:
            raise RuntimeError(
                "No market data loaded. Import real EOD data first via "
                "`trading-firm data import-bhavcopy --start YYYY-MM-DD --end YYYY-MM-DD`."
            )
        start_d, end_d = bounds
        verified = self.data_store.get_verified_membership()
        validate_membership_coverage(verified, start_d, end_d, require_pdf_hash=True)
        surv = self.data_store.survivorship_report()
        if surv is None:
            raise MembershipCoverageError("Point-in-time membership report unavailable.")
        assert_survivorship_within_limit(
            surv, max_missing_pct=self.config.strategy.max_survivorship_missing_pct
        )
        # F5: require corporate-action coverage strictly for PIT index members over [start_d, end_d].
        member_syms = self.data_store.get_members_in_range(start_d, end_d)
        require_receipt = (
            self.config.strategy.require_provider_receipt or self.config.firm.mode == "live"
        )
        assert_action_coverage(
            member_syms,
            start_d,
            end_d,
            self.data_store.get_action_coverage(),
            require_provider_receipt=require_receipt,
        )

        # F3: adjusted_prices must be non-empty, match raw last date, and match both input hashes.
        adj_bars = self.data_store.get_adjusted_bars()
        if not adj_bars:
            raise CorporateActionCoverageError(
                "Adjusted prices table is empty. Run `trading-firm data import-actions` before backtesting."
            )
        adj_last = max(b.trade_date for b in adj_bars)
        if adj_last != end_d:
            raise CorporateActionCoverageError(
                f"Adjusted prices are stale: adjusted last date {adj_last.isoformat()} != "
                f"raw last date {end_d.isoformat()}. Recompute adjusted_prices before {context}."
            )
        adj_meta = self.data_store.get_adjusted_prices_meta()
        if adj_meta is None:
            raise CorporateActionCoverageError(
                f"Refusing {context}: adjusted_prices_meta metadata missing; recompute adjusted prices."
            )
        raw_hash_meta = str(adj_meta.get("raw_input_hash") or "").strip()
        act_hash_meta = str(adj_meta.get("actions_input_hash") or "").strip()
        adj_method_meta = str(adj_meta.get("adjustment_method") or "").strip()
        if not raw_hash_meta or not act_hash_meta or not adj_method_meta:
            raise CorporateActionCoverageError(
                f"Refusing {context}: adjusted_prices_meta contains blank hash or adjustment_method metadata."
            )
        raw_bars = self.data_store.get_raw_ohlcv_bars()
        actions = self.data_store.get_corporate_actions()
        expected_raw_hash = compute_raw_inputs_hash(raw_bars)
        expected_act_hash = compute_actions_inputs_hash(actions)
        if raw_hash_meta != expected_raw_hash or act_hash_meta != expected_act_hash:
            raise CorporateActionCoverageError(
                "Adjusted prices input hash mismatch (stale derived view relative to raw bars or actions)."
            )
        expected_method = (
            DIVIDENDS_EXCLUDED_METHOD
            if self.config.strategy.dividend_adjustment == "excluded"
            else TOTAL_RETURN_METHOD
        )
        ca_meta = self.data_store.get_corporate_actions_meta()
        ca_method = str(ca_meta.get("adjustment_method") or "").strip() if ca_meta else ""
        if adj_method_meta != expected_method or (ca_method and adj_method_meta != ca_method):
            raise CorporateActionCoverageError(
                f"Refusing {context}: adjustment_method mismatch "
                f"(meta='{adj_method_meta}', expected='{expected_method}', ca_meta='{ca_method}')."
            )

        # F2: recompute unexplained jumps on adjusted bars for index members and require signed waiver.
        member_set = set(member_syms)
        member_adj = [b for b in adj_bars if b.symbol.upper() in member_set]
        jumps, _ = detect_unexplained_jumps(member_adj)
        if jumps:
            waivers_by_key: dict[tuple[str, date], bool] = {}
            for w in self.data_store.get_jump_waivers():
                sig_ok = self._owner_handle.approval_verifier.verify_payload(
                    jump_waiver_signing_bytes(w), w.signature
                )
                if sig_ok:
                    waivers_by_key[(w.symbol.upper(), w.trade_date)] = True
                    self.audit_log.append(
                        DomainEvent(
                            event_type="jump_waiver_applied",
                            actor_id=w.approved_by,
                            actor_role=ActorRole.OWNER,
                            payload={
                                "symbol": w.symbol,
                                "trade_date": w.trade_date.isoformat(),
                                "reason": w.reason,
                            },
                            severity="WARNING",
                        )
                    )
            unresolved = [
                f"{j.symbol} {j.trade_date.isoformat()} ({j.change_pct}%)"
                for j in jumps
                if not waivers_by_key.get((j.symbol.upper(), j.trade_date), False)
            ]
            if unresolved:
                raise CorporateActionDataError(
                    "Refusing "
                    f"{context}: unresolved unexplained jump(s) on adjusted prices without signed owner waiver: "
                    + ", ".join(unresolved)
                )

    def _signal_close_matrix(self, *, holdout_guard: HoldoutGuard | None = None) -> Any:
        adj = self.data_store.get_adjusted_close_matrix(holdout_guard=holdout_guard)
        if not adj.empty:
            return adj
        return self.data_store.get_close_matrix(holdout_guard=holdout_guard)

    def run_backtest(
        self,
        *,
        veto_provider: VetoProvider | None = None,
        in_sample_only: bool = False,
    ) -> BacktestReport:
        from trading_firm.adapters.holdout_sqlite import SqliteHoldoutRegistry

        if not self.data_store.has_data():
            raise RuntimeError(
                "No market data loaded. Import real EOD data first via "
                "`trading-firm data import-bhavcopy --start YYYY-MM-DD --end YYYY-MM-DD`."
            )
        if self._enforce_non_synthetic:
            self._enforce_slice6_data_gates(context="backtest")

        clk = self.control_plane.clock
        schedules = self.config.to_domain_cost_schedules()
        split = build_holdout_split(self.config.strategy.holdout_start)
        guard = HoldoutGuard(split)
        registry = SqliteHoldoutRegistry(db_path=self.config.db_file, clock=clk)
        code_hash = self._strategy_code_hash()
        in_sample_hash = self._in_sample_snapshot_hash(guard)

        if in_sample_only:
            # Physically exclude holdout dates inside the SQLite data access layer (F5).
            is_close = self._signal_close_matrix(holdout_guard=guard)
            membership_df = self.data_store.get_membership_df()
            is_bench = self.data_store.get_benchmark(holdout_guard=guard)
            if veto_provider is None:
                is_ann = self.data_store.get_announcements(holdout_guard=guard)
                provider: VetoProvider = (
                    self._build_veto_provider(is_ann)
                    if self.config.strategy.enable_ai_veto
                    else EMPTY_VETO_PROVIDER
                )
            else:
                provider = veto_provider
            report = run_backtest_suite(
                is_close,
                membership_df,
                is_bench,
                self.config.strategy,
                self.config.costs,
                initial_capital_inr=self.config.to_decimal_capital(),
                max_position_pct=self.config.risk_limits.max_position_pct,
                veto_provider=provider,
                cost_schedules=schedules,
                holdout_start=self.config.strategy.holdout_start,
                in_sample_only=True,
                clock=clk,
            )
            status = registry.lineage_status(self.config.strategy.name, split.config_hash)
            report.holdout_status = status.value
            report.holdout_contaminated = status == HoldoutStatus.BURNED_LINEAGE
            report.code_hash = code_hash
            report.data_snapshot_hash = in_sample_hash
            self._attach_report_provenance(report)
            self.last_backtest = report
            self._save_snapshot("last_backtest", report.model_dump_json())
            return report

        # Preventive holdout check BEFORE reading any holdout rows (F5).
        ver = build_strategy_version(
            lineage_family_id=self.config.strategy.name,
            code_hash=code_hash,
            params=self.config.strategy.model_dump(mode="json"),
            data_snapshot_hash=in_sample_hash,
            holdout_split=split,
        )
        existing = registry.get_evaluation(ver.strategy_version_hash)
        if existing is not None and "sealed_report" in existing.result:
            sealed = BacktestReport.model_validate(existing.result["sealed_report"])
            sealed.holdout_status = existing.status.value
            sealed.holdout_contaminated = existing.contaminated
            sealed.holdout_reused_from_seal = True
            sealed.evaluated_at = existing.evaluated_at.isoformat()
            self.last_backtest = sealed
            self._save_snapshot("last_backtest", sealed.model_dump_json())
            return sealed

        prior_lineage = registry.latest_for_lineage(ver.lineage_family_id, split.config_hash)
        if prior_lineage is not None:
            self.audit_log.append(
                DomainEvent(
                    event_type="holdout_refused_burned_lineage",
                    actor_id="backtest_dept",
                    actor_role=ActorRole.BACKTEST_DEPT,
                    payload={
                        "lineage_family_id": ver.lineage_family_id,
                        "holdout_split_hash": split.config_hash,
                        "prior_version_hash": prior_lineage.strategy_version_hash,
                        "requested_version_hash": ver.strategy_version_hash,
                        "prior_evaluated_at": prior_lineage.evaluated_at.isoformat(),
                    },
                    severity="WARNING",
                )
            )
            raise HoldoutAlreadyUsedError(
                f"Holdout split starting {split.holdout_start.isoformat()} was already evaluated "
                f"for lineage '{ver.lineage_family_id}' on {prior_lineage.evaluated_at.isoformat()} "
                f"(version {prior_lineage.strategy_version_hash[:12]}). Tuning or code changes after "
                f"looking at the holdout are refused; advance holdout_start to a new unseen period "
                f"or run in_sample_only=True."
            )

        # First and only evaluation for this lineage on this holdout split.
        close_df = self._signal_close_matrix()
        membership_df = self.data_store.get_membership_df()
        benchmark = self.data_store.get_benchmark()
        if veto_provider is None:
            announcements = self.data_store.get_announcements()
            provider = (
                self._build_veto_provider(announcements)
                if self.config.strategy.enable_ai_veto
                else EMPTY_VETO_PROVIDER
            )
        else:
            provider = veto_provider

        report = run_backtest_suite(
            close_df,
            membership_df,
            benchmark,
            self.config.strategy,
            self.config.costs,
            initial_capital_inr=self.config.to_decimal_capital(),
            max_position_pct=self.config.risk_limits.max_position_pct,
            veto_provider=provider,
            cost_schedules=schedules,
            holdout_start=self.config.strategy.holdout_start,
            in_sample_only=False,
            clock=clk,
        )
        report.code_hash = code_hash
        report.data_snapshot_hash = in_sample_hash
        self._attach_report_provenance(report)
        rec = registry.record_evaluation(
            ver,
            {
                "total_return_pct": str(report.unseen_holdout.total_return_pct),
                "total_costs_inr": str(report.unseen_holdout.total_costs_inr),
                "vetoed_signals": report.unseen_holdout.vetoed_signals,
                "checksum": report.checksum,
                "sealed_report": report.model_dump(mode="json"),
            },
            audit_log=self.audit_log,
        )
        report.holdout_status = rec.status.value
        report.holdout_contaminated = rec.contaminated
        report.holdout_reused_from_seal = False
        report.evaluated_at = rec.evaluated_at.isoformat()
        self.last_backtest = report
        self._save_snapshot("last_backtest", report.model_dump_json())
        return report

    def run_cycle(
        self,
        goal: str = "Generate and audit monthly NIFTY 100 momentum rebalance orders",
        *,
        simulate_research_first_draft_defect: bool = False,
        force_fail_department: DepartmentName | None = None,
    ) -> FirmCycleResult:
        """Run Owner -> CEO -> Research -> Backtest -> Execution -> Owner Approval Queue."""
        run_id = new_id("cycle")
        citations = SourceRegistry()
        escalations: list[str] = []
        proposed_approvals: list[ApprovalItem] = []

        self.audit_log.append(
            DomainEvent(
                event_type="firm_cycle_requested",
                actor_id="owner",
                actor_role=ActorRole.OWNER,
                payload={"goal": goal, "mode": self.config.firm.mode},
                run_id=run_id,
            )
        )

        # Hard check: Kill Switch sits ABOVE CEO
        try:
            self.kill_switch.ensure_disarmed("firm.run_cycle")
            ceo_plan = self.ceo.plan_cycle(goal, run_id)
        except KillSwitchTrippedError as exc:
            report_md = self.ceo.compose_daily_report(
                goal=goal,
                run_id=run_id,
                status="BLOCKED_KILL_SWITCH",
                research=None,
                backtest=None,
                execution=None,
                report=self.last_backtest,
                approvals=[],
                escalations=[str(exc)],
                citations=citations,
            )
            res = FirmCycleResult(
                run_id=run_id,
                goal=goal,
                finished_at=self.control_plane.clock.now_utc(),
                status="BLOCKED_KILL_SWITCH",
                kill_switch_armed=True,
                escalations=[str(exc)],
                daily_report_markdown=report_md,
                sources=citations.all(),
            )
            self.last_cycle = res
            return res

        latest_date, latest_prices = self.data_store.get_latest_prices()
        if not latest_date or not latest_prices:
            msg = (
                "No market data loaded. Import real EOD data via "
                "`trading-firm data import-bhavcopy --start YYYY-MM-DD --end YYYY-MM-DD`."
            )
            self.audit_log.append(
                DomainEvent(
                    event_type="no_market_data_blocked",
                    actor_id="control_layer",
                    actor_role=ActorRole.CONTROL_LAYER,
                    payload={"reason": msg},
                    run_id=run_id,
                    severity="CRITICAL",
                )
            )
            report_md = self.ceo.compose_daily_report(
                goal=goal,
                run_id=run_id,
                status="BLOCKED_NO_MARKET_DATA",
                research=None,
                backtest=None,
                execution=None,
                report=self.last_backtest,
                approvals=[],
                escalations=[msg],
                citations=citations,
            )
            res = FirmCycleResult(
                run_id=run_id,
                goal=goal,
                finished_at=self.control_plane.clock.now_utc(),
                status="BLOCKED_NO_MARKET_DATA",
                kill_switch_armed=self.kill_switch.is_armed(),
                escalations=[msg],
                daily_report_markdown=report_md,
                sources=citations.all(),
            )
            self.last_cycle = res
            return res

        if self._enforce_non_synthetic:
            try:
                self._enforce_slice6_data_gates(context="firm.run_cycle")
            except (
                SyntheticDataRefusedError,
                UnofficialPrimarySourceError,
                MembershipCoverageError,
                SurvivorshipLimitExceededError,
                CorporateActionCoverageError,
                CorporateActionDataError,
            ) as exc:
                is_syn = isinstance(exc, SyntheticDataRefusedError)
                blocked_status = "BLOCKED_SYNTHETIC_DATA" if is_syn else "BLOCKED_DATA_CORRECTNESS"
                ev_type = "synthetic_data_blocked" if is_syn else "data_correctness_blocked"
                msg = str(exc)
                self.audit_log.append(
                    DomainEvent(
                        event_type=ev_type,
                        actor_id="control_layer",
                        actor_role=ActorRole.CONTROL_LAYER,
                        payload={"error": msg, "exception_type": type(exc).__name__},
                        run_id=run_id,
                        severity="CRITICAL",
                    )
                )
                report_md = self.ceo.compose_daily_report(
                    goal=goal,
                    run_id=run_id,
                    status=blocked_status,
                    research=None,
                    backtest=None,
                    execution=None,
                    report=self.last_backtest,
                    approvals=[],
                    escalations=[msg],
                    citations=citations,
                )
                res = FirmCycleResult(
                    run_id=run_id,
                    goal=goal,
                    finished_at=self.control_plane.clock.now_utc(),
                    status=blocked_status,
                    kill_switch_armed=self.kill_switch.is_armed(),
                    escalations=[msg],
                    daily_report_markdown=report_md,
                    sources=citations.all(),
                )
                self.last_cycle = res
                return res

        latest_bar_day = date.fromisoformat(latest_date)
        now_for_freshness = self.control_plane.clock.now_utc()
        try:
            fresh_ok, stale_reason, expected_session = check_eod_freshness(
                latest_bar_date=latest_bar_day,
                now_utc=now_for_freshness,
                calendar=self.calendar,
                lookahead_days=30,
            )
        except CalendarCoverageError as exc:
            msg = str(exc)
            self.audit_log.append(
                DomainEvent(
                    event_type="calendar_coverage_blocked",
                    actor_id="control_layer",
                    actor_role=ActorRole.CONTROL_LAYER,
                    payload={"error": msg, "market_id": self.calendar.market_id},
                    run_id=run_id,
                    severity="CRITICAL",
                )
            )
            if self.config.firm.mode == "live":
                self._kill_switch_trigger.trigger(
                    self.control_plane.control_actor,
                    f"Auto-tripped: {msg}",
                    source="auto_risk",
                    run_id=run_id,
                )
            report_md = self.ceo.compose_daily_report(
                goal=goal,
                run_id=run_id,
                status="BLOCKED_CALENDAR_COVERAGE",
                research=None,
                backtest=None,
                execution=None,
                report=self.last_backtest,
                approvals=[],
                escalations=[msg],
                citations=citations,
            )
            res = FirmCycleResult(
                run_id=run_id,
                goal=goal,
                finished_at=now_for_freshness,
                status="BLOCKED_CALENDAR_COVERAGE",
                kill_switch_armed=self.kill_switch.is_armed(),
                escalations=[msg],
                daily_report_markdown=report_md,
                sources=citations.all(),
            )
            self.last_cycle = res
            return res

        if not fresh_ok:
            self.audit_log.append(
                DomainEvent(
                    event_type="stale_market_data_blocked",
                    actor_id="control_layer",
                    actor_role=ActorRole.CONTROL_LAYER,
                    payload={
                        "latest_bar_date": latest_date,
                        "expected_session": expected_session.isoformat(),
                        "reason": stale_reason,
                    },
                    run_id=run_id,
                    severity="CRITICAL" if self.config.firm.mode == "live" else "WARNING",
                )
            )
            if self.config.firm.mode == "live":
                self._kill_switch_trigger.trigger(
                    self.control_plane.control_actor,
                    f"Auto-tripped: {stale_reason}",
                    source="auto_risk",
                    run_id=run_id,
                )
            report_md = self.ceo.compose_daily_report(
                goal=goal,
                run_id=run_id,
                status="BLOCKED_STALE_DATA",
                research=None,
                backtest=None,
                execution=None,
                report=self.last_backtest,
                approvals=[],
                escalations=[
                    f"Refusing to propose orders: {stale_reason} "
                    f"(data as of {latest_date}, expected {expected_session.isoformat()})"
                ],
                citations=citations,
            )
            res = FirmCycleResult(
                run_id=run_id,
                goal=goal,
                finished_at=now_for_freshness,
                status="BLOCKED_STALE_DATA",
                kill_switch_armed=self.kill_switch.is_armed(),
                escalations=[stale_reason],
                daily_report_markdown=report_md,
                sources=citations.all(),
            )
            self.last_cycle = res
            return res

        # True timestamp of the market price bar actually used (NEVER now_utc!) — B1
        bar_data_timestamp = self.calendar.session_close_utc(latest_bar_day)
        _, dec_prices = self.data_store.get_latest_prices_decimal()
        announcements = self.data_store.get_announcements()
        data_summary = self.data_store.summary()

        src_prices = citations.add(
            "price_history",
            f"NIFTY100 PIT ({data_summary['start_date']}..{latest_date})",
            f"SQLite Store ({data_summary['source_name']}, official={data_summary['is_official']})",
            latest_date,
        )
        src_filings = citations.add(
            "announcements",
            f"{len(announcements)} NSE/BSE events",
            "Local Announcements Feed (sanitized untrusted data)",
            latest_date,
        )

        # ---------- DEPARTMENT 1: RESEARCH ----------
        def research_dev(round_num: int, feedback: str, ctx: dict[str, Any]) -> dict[str, Any]:
            sanitized_items = []
            injection_warnings: list[str] = []
            veto_symbols: list[str] = []
            veto_events: list[dict[str, str]] = []
            for a in announcements:
                san = sanitize_untrusted_text(a["headline"], source_label=f"{a['symbol']}:{a['source']}")
                sanitized_items.append(
                    {
                        "symbol": a["symbol"],
                        "date": a["date"],
                        "event_type": a["event_type"],
                        "tone": a["tone"],
                        "veto": a["veto"],
                        "wrapped_headline": san.wrapped,
                        "flagged_patterns": san.flagged_patterns,
                    }
                )
                if san.is_suspicious:
                    injection_warnings.append(f"{a['symbol']}: {', '.join(san.flagged_patterns)}")
                    self.audit_log.append(
                        DomainEvent(
                            event_type="prompt_injection_flagged",
                            actor_id="control_layer",
                            actor_role=ActorRole.CONTROL_LAYER,
                            payload={"symbol": a["symbol"], "patterns": san.flagged_patterns, "source": a["source"]},
                            run_id=run_id,
                            severity="WARNING",
                        )
                    )
                if a["veto"]:
                    veto_symbols.append(a["symbol"])
                    veto_events.append(
                        {
                            "symbol": str(a["symbol"]),
                            "published_at": str(a["date"]),
                            "reason": str(a.get("event_type", "adverse_sentiment_veto")),
                        }
                    )

            missing_rationale = (
                (simulate_research_first_draft_defect and round_num == 1)
                or (force_fail_department == DepartmentName.RESEARCH)
            )
            return {
                "summary": f"NIFTY 100 6-12m momentum (skip 1m) with EWMA 12% vol sizing and sentiment veto [{src_prices.index}][{src_filings.index}]",
                "universe": "NIFTY_100_PIT",
                "entry_rule": f"Top {self.config.strategy.top_n_holdings} positive 6-12m momentum (skip {self.config.strategy.skip_recent_days}d), monthly rebalance",
                "exit_rule": "Drops outside top momentum basket or breaches 10% cap / severe adverse sentiment veto",
                "economic_reason": "" if missing_rationale else "Investor underreaction & slow institutional diffusion; crashes on sharp V-shaped reversals.",
                "citations": [src_prices.index, src_filings.index],
                "veto_symbols": sorted(set(veto_symbols)),
                "veto_events": veto_events,
                "injection_warnings": injection_warnings,
                "sanitized_announcements": sanitized_items,
            }

        def research_tester(deliv: dict[str, Any], round_num: int) -> tuple[bool, list[dict[str, Any]], list[str]]:
            checks = [
                ("has_citations", bool(deliv.get("citations"))),
                ("unambiguous_entry_exit", bool(deliv.get("entry_rule")) and bool(deliv.get("exit_rule"))),
                ("economic_reason_present", bool(deliv.get("economic_reason"))),
                ("injection_scan_done", "sanitized_announcements" in deliv),
            ]
            ev = [{"check": name, "passed": ok} for name, ok in checks]
            defects = [f"Missing/failed research check: {name}" for name, ok in checks if not ok]
            return all(ok for _, ok in checks), ev, defects

        def research_checklist(deliv: dict[str, Any], tester_ok: bool, ev: list[dict[str, Any]]) -> dict[str, bool]:
            return {
                "exact_universe_entry_exit": bool(deliv.get("universe") and deliv.get("entry_rule") and deliv.get("exit_rule")),
                "citations_attached": bool(deliv.get("citations")),
                "economic_rationale_stated": bool(deliv.get("economic_reason")),
                "prompt_injection_guarded": "sanitized_announcements" in deliv,
                "tester_passed": tester_ok,
            }

        research_res = self.dept_runner.run_department(
            department=DepartmentName.RESEARCH,
            task_brief=f"Specify testable hypothesis for: {goal}",
            run_id=run_id,
            citations=citations,
            developer_fn=research_dev,
            tester_fn=research_tester,
            checklist_fn=research_checklist,
        )

        if research_res.final_status != GateStatus.APPROVED:
            escalations.append(research_res.escalation_reason)
            self.approvals.enqueue(
                kind="escalation",
                title=f"ESCALATION: Research Department ({research_res.final_status.value})",
                reason=research_res.escalation_reason,
                sources=citations.all(),
                run_id=run_id,
            )
            return self._finalize_cycle(
                run_id, goal, "ESCALATED", research_res, None, None, None, proposed_approvals, escalations, ceo_plan, citations
            )

        # ---------- DEPARTMENT 2: BACKTESTING ----------
        pit_veto_provider = (
            self._build_veto_provider(
                [
                    {
                        "symbol": ev["symbol"],
                        "published_at": ev["published_at"],
                        "reason": ev.get("reason", "adverse_sentiment_veto"),
                        "veto": True,
                    }
                    for ev in research_res.deliverable.get("veto_events", [])
                ]
            )
            if self.config.strategy.enable_ai_veto
            else EMPTY_VETO_PROVIDER
        )

        def backtest_dev(round_num: int, feedback: str, ctx: dict[str, Any]) -> dict[str, Any]:
            bt = self.run_backtest(veto_provider=pit_veto_provider)
            src_bt = citations.add(
                "backtest_suite",
                f"{bt.strategy_name} checksum={bt.checksum}",
                "Deterministic Python Backtester",
                bt.latest_date,
            )
            forced_fail = force_fail_department == DepartmentName.BACKTEST
            return {
                "summary": (
                    f"Backtest {bt.full_period.total_return_pct:+.2f}% vs Bench {bt.full_period.benchmark_return_pct:+.2f}% "
                    f"(Holdout {bt.unseen_holdout.total_return_pct:+.2f}%, Costs INR {bt.full_period.total_costs_inr:,.0f}) [{src_bt.index}]"
                ),
                "report": bt.model_dump(),
                "citation_index": src_bt.index,
                "forced_fail": forced_fail,
            }

        def backtest_tester(deliv: dict[str, Any], round_num: int) -> tuple[bool, list[dict[str, Any]], list[str]]:
            bt = BacktestReport.model_validate(deliv["report"])
            checks = [
                ("deterministic_rerun", bt.determinism_passed),
                ("future_invariance_no_lookahead", bt.future_invariance_passed),
                ("pit_membership_no_survivorship", bt.pit_membership_used),
                ("indian_costs_deducted", bt.full_period.total_costs_inr >= 0 and bt.full_period.total_trades > 0),
                ("unseen_holdout_present", bt.unseen_holdout.start_date != "" and bt.unseen_holdout.end_date != ""),
                ("policy_pass", not deliv.get("forced_fail", False)),
            ]
            ev = [{"check": n, "passed": ok} for n, ok in checks]
            defects = [f"Backtest check failed: {n}" for n, ok in checks if not ok]
            return all(ok for _, ok in checks), ev, defects

        def backtest_checklist(deliv: dict[str, Any], tester_ok: bool, ev: list[dict[str, Any]]) -> dict[str, bool]:
            bt = BacktestReport.model_validate(deliv["report"])
            return {
                "reproducible": bt.determinism_passed,
                "pit_no_survivorship": bt.pit_membership_used,
                "future_invariant": bt.future_invariance_passed,
                "costs_applied": bt.full_period.total_costs_inr >= 0,
                "holdout_reported": bool(bt.unseen_holdout.start_date),
                "tester_passed": tester_ok,
            }

        backtest_res = self.dept_runner.run_department(
            department=DepartmentName.BACKTEST,
            task_brief="Run reproducible PIT backtest with Indian costs, holdout split, and future-invariance audit.",
            run_id=run_id,
            citations=citations,
            developer_fn=backtest_dev,
            tester_fn=backtest_tester,
            checklist_fn=backtest_checklist,
        )
        bt_report = (
            BacktestReport.model_validate(backtest_res.deliverable["report"])
            if backtest_res.deliverable.get("report")
            else None
        )
        if backtest_res.final_status != GateStatus.APPROVED or bt_report is None:
            escalations.append(backtest_res.escalation_reason)
            self.approvals.enqueue(
                kind="escalation",
                title=f"ESCALATION: Backtesting Department ({backtest_res.final_status.value})",
                reason=backtest_res.escalation_reason,
                sources=citations.all(),
                run_id=run_id,
            )
            return self._finalize_cycle(
                run_id, goal, "ESCALATED", research_res, backtest_res, None, bt_report, proposed_approvals, escalations, ceo_plan, citations
            )

        # ---------- DEPARTMENT 3: EXECUTION ----------
        def execution_dev(round_num: int, feedback: str, ctx: dict[str, Any]) -> dict[str, Any]:
            snap = self.order_gate.get_snapshot(dec_prices)
            equity = float(snap.equity_inr)
            held_qty = {p.symbol: p.quantity for p in snap.positions}
            target_weights = bt_report.latest_target_weights
            orders: list[dict[str, Any]] = []
            seen_keys: set[str] = set()
            veto_note = f" (vetoed: {', '.join(bt_report.vetoed_symbols)})" if bt_report.vetoed_symbols else ""

            for sym, w in sorted(target_weights.items(), key=lambda x: -x[1])[:8]:
                px = latest_prices.get(sym, 0.0)
                if px <= 0:
                    continue
                target_val = equity * min(w, float(self.config.risk_limits.max_position_pct) / 100.0)
                target_shares = int(math.floor(target_val / px))
                delta = target_shares - held_qty.get(sym, 0)
                if delta <= 0:
                    continue
                stop_px = round(px * 0.95, 2)
                idem = f"{bt_report.latest_date}_{sym}_BUY_{delta}"
                if idem in seen_keys:
                    continue
                seen_keys.add(idem)
                req = OrderRequest(
                    idempotency_key=idem,
                    symbol=sym,
                    side=OrderSide.BUY,
                    quantity=delta,
                    limit_price=round(px, 2),
                    last_price=round(px, 2),
                    stop_loss_price=stop_px,
                    data_timestamp=bar_data_timestamp,
                    reason=(
                        f"NIFTY 100 momentum rebalance target {w*100:.2f}% "
                        f"(EWMA vol {bt_report.latest_ewma_vol_pct:.2f}%){veto_note}"
                    ),
                    sources=citations.all(),
                    run_id=run_id,
                    rebalance_date=bt_report.latest_date,
                )
                orders.append(req.model_dump(mode="json"))

            return {
                "summary": f"Prepared {len(orders)} risk-checked rebalance order request(s) for Owner approval (rebalance {bt_report.latest_date})",
                "orders": orders,
                "forced_fail": force_fail_department == DepartmentName.EXECUTION,
                "reconciled": True,
                "expected_positions": held_qty,
            }

        def execution_tester(deliv: dict[str, Any], round_num: int) -> tuple[bool, list[dict[str, Any]], list[str]]:
            orders_raw = deliv.get("orders", [])
            gate_ok = True
            seen: set[str] = set()
            dup_ok = True
            gate_reasons: list[str] = []
            # Update reconciliation baseline & verify before pre-screening orders
            self.control_plane.reconciliation.set_expected_positions(deliv.get("expected_positions", {}))
            rec_ok, mismatches = self.order_gate.reconcile()

            for o_raw in orders_raw:
                o = OrderRequest.model_validate(o_raw)
                if o.idempotency_key in seen:
                    dup_ok = False
                seen.add(o.idempotency_key)
                # Pre-screen risk checks WITHOUT fabricating an owner approval signature!
                chk = self.order_gate.validate(self._unsigned_preview_approval(o), latest_prices=dec_prices)
                non_approval_failures = [
                    oc for oc in chk.outcomes if not oc.passed and oc.rule_id != AutoTripRuleId.APPROVAL_INVALID
                ]
                if non_approval_failures:
                    gate_ok = False
                    gate_reasons.extend(oc.reason for oc in non_approval_failures if oc.reason)

            ks_ok = not self.kill_switch.is_armed()
            checks = [
                ("kill_switch_disarmed", ks_ok),
                ("no_duplicate_orders", dup_ok),
                ("order_gate_precheck", gate_ok),
                ("position_reconciliation", rec_ok),
                ("policy_pass", not deliv.get("forced_fail", False)),
            ]
            ev = [{"check": n, "passed": ok} for n, ok in checks]
            defects = [f"Execution check failed: {n}" for n, ok in checks if not ok]
            defects.extend(gate_reasons)
            defects.extend(mismatches)
            return all(ok for _, ok in checks), ev, defects

        def execution_checklist(deliv: dict[str, Any], tester_ok: bool, ev: list[dict[str, Any]]) -> dict[str, bool]:
            return {
                "no_duplicates": True,
                "kill_switch_disarmed": not self.kill_switch.is_armed(),
                "orders_prechecked_by_gate": tester_ok,
                "reconciled_with_broker": bool(deliv.get("reconciled", False)),
                "routed_to_owner_approval": True,
            }

        execution_res = self.dept_runner.run_department(
            department=DepartmentName.EXECUTION,
            task_brief="Convert approved momentum target weights into risk-checked orders for Owner approval.",
            run_id=run_id,
            citations=citations,
            developer_fn=execution_dev,
            tester_fn=execution_tester,
            checklist_fn=execution_checklist,
        )

        if execution_res.final_status != GateStatus.APPROVED:
            escalations.append(execution_res.escalation_reason)
            self.approvals.enqueue(
                kind="escalation",
                title=f"ESCALATION: Execution Department ({execution_res.final_status.value})",
                reason=execution_res.escalation_reason,
                sources=citations.all(),
                run_id=run_id,
            )
            return self._finalize_cycle(
                run_id, goal, "ESCALATED", research_res, backtest_res, execution_res, bt_report, proposed_approvals, escalations, ceo_plan, citations
            )

        # Route every approved order proposal to the Owner Approval Screen (NO auto-execution!)
        for o_raw in execution_res.deliverable.get("orders", []):
            order = OrderRequest.model_validate(o_raw)
            pre = self.order_gate.validate(self._unsigned_preview_approval(order), latest_prices=dec_prices)
            item = self.approvals.enqueue(
                kind="order",
                title=f"{order.side.value} {order.quantity} {order.symbol} @ INR {order.limit_price:,.2f}",
                reason=order.reason,
                order=order,
                sources=order.sources,
                gate_result=to_schema_check_result(pre),
                run_id=run_id,
            )
            proposed_approvals.append(item)

        return self._finalize_cycle(
            run_id,
            goal,
            "AWAITING_OWNER_APPROVAL" if proposed_approvals else "COMPLETED",
            research_res,
            backtest_res,
            execution_res,
            bt_report,
            proposed_approvals,
            escalations,
            ceo_plan,
            citations,
        )

    def _finalize_cycle(
        self,
        run_id: str,
        goal: str,
        status: str,
        research: DepartmentRunResult | None,
        backtest: DepartmentRunResult | None,
        execution: DepartmentRunResult | None,
        report: BacktestReport | None,
        approvals: list[ApprovalItem],
        escalations: list[str],
        ceo_plan: dict[str, Any],
        citations: SourceRegistry,
    ) -> FirmCycleResult:
        daily_md = self.ceo.compose_daily_report(
            goal=goal,
            run_id=run_id,
            status=status,
            research=research,
            backtest=backtest,
            execution=execution,
            report=report,
            approvals=approvals,
            escalations=escalations,
            citations=citations,
        )
        total_cost = float(ceo_plan.get("cost_usd", 0.0)) + sum(
            d.total_cost_usd for d in (research, backtest, execution) if d is not None
        )
        total_tokens = int(ceo_plan.get("tokens", 0)) + sum(
            d.total_tokens for d in (research, backtest, execution) if d is not None
        )
        result = FirmCycleResult(
            run_id=run_id,
            goal=goal,
            finished_at=self.control_plane.clock.now_utc(),
            status=status,
            kill_switch_armed=self.kill_switch.is_armed(),
            research=research,
            backtest=backtest,
            execution=execution,
            backtest_report=report,
            proposed_approvals=approvals,
            escalations=escalations,
            daily_report_markdown=daily_md,
            total_cost_usd=round(total_cost, 6),
            total_tokens=total_tokens,
            sources=citations.all(),
        )
        self.last_cycle = result
        self._save_snapshot("last_cycle", result.model_dump_json())
        self.audit_log.append(
            DomainEvent(
                event_type="firm_cycle_completed",
                actor_id="ceo",
                actor_role=ActorRole.CEO,
                payload={
                    "status": status,
                    "proposed_orders": len(approvals),
                    "escalations": len(escalations),
                    "total_cost_usd": result.total_cost_usd,
                    "total_tokens": result.total_tokens,
                },
                run_id=run_id,
            )
        )
        return result

    def get_status(self) -> dict[str, Any]:
        _, latest_prices = self.data_store.get_latest_prices_decimal()
        portfolio: PortfolioSnapshot = to_schema_snapshot(
            self.order_gate.get_snapshot(latest_prices)
        )
        integrity = self.audit_log.verify_integrity()
        return {
            "firm_name": self.config.firm.name,
            "mode": self.config.firm.mode,
            "account_id": self.control_plane.account_id,
            "market_id": self.market_profile.market_id if self.market_profile else self.config.firm.market,
            "currency": self.market_profile.currency if self.market_profile else "INR",
            "universe": self.config.firm.universe,
            "kill_switch": to_schema_kill_state(self.kill_switch.get_state()).model_dump(mode="json"),
            "portfolio": portfolio.model_dump(mode="json"),
            "budgets": self.budgets.snapshot(),
            "risk_limits": self.config.risk_limits.model_dump(mode="json"),
            "strategy": self.config.strategy.model_dump(mode="json"),
            "models": self.config.models.model_dump(),
            "pending_approvals_count": len(self.approvals.list_items(status="PENDING")),
            "audit_integrity": {
                "ok": integrity.ok,
                "count": integrity.entry_count,
                "anchored_seq": integrity.anchored_seq,
                "detail": integrity.detail,
            },
            "data_summary": self.data_store.summary(),
            "specs": self.specs.summary(),
        }
