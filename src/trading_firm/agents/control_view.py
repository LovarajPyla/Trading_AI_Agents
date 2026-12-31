"""Thin boundary converters between pure Decimal domain types and Pydantic API/UI schemas."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from trading_firm.domain.types import (
    ApprovedOrder,
    AuditEntry,
    Fill,
)
from trading_firm.domain.types import InstrumentType as DomainInstrumentType
from trading_firm.domain.types import KillSwitchState as DomainKillSwitchState
from trading_firm.domain.types import OrderCheckResult as DomainOrderCheckResult
from trading_firm.domain.types import OrderRequest as DomainOrderRequest
from trading_firm.domain.types import OrderSide as DomainOrderSide
from trading_firm.domain.types import PortfolioSnapshot as DomainPortfolioSnapshot
from trading_firm.models.schemas import (
    FillReport,
    KillSwitchState,
    OrderCheckResult,
    OrderRequest,
    OrderSide,
    PortfolioSnapshot,
    Position,
)


def to_decimal_prices(prices: dict[str, float] | None) -> dict[str, Decimal] | None:
    if prices is None:
        return None
    return {k: Decimal(str(v)) for k, v in prices.items()}


def to_domain_order(req: OrderRequest) -> DomainOrderRequest:
    return DomainOrderRequest(
        order_id=req.order_id,
        idempotency_key=req.idempotency_key,
        symbol=req.symbol,
        side=DomainOrderSide(req.side.value),
        quantity=req.quantity,
        limit_price=Decimal(str(req.limit_price)),
        last_price=Decimal(str(req.last_price)),
        data_timestamp=req.data_timestamp,
        instrument_type=DomainInstrumentType(req.instrument_type.value),
        reference_close=Decimal(str(req.last_price)),
        stop_loss_price=Decimal(str(req.stop_loss_price)) if req.stop_loss_price is not None else None,
        reason=req.reason,
        run_id=req.run_id,
    )


def to_schema_fill(fill: Fill) -> FillReport:
    return FillReport(
        fill_id=fill.fill_id,
        order_id=fill.order_id,
        symbol=fill.symbol,
        side=OrderSide(fill.side.value),
        quantity=fill.quantity,
        requested_price=float(fill.requested_price),
        fill_price=float(fill.fill_price),
        notional_inr=float(fill.notional_inr),
        total_charges_inr=float(fill.total_charges_inr),
        slippage_bps=float(fill.slippage_bps),
        filled_at=fill.filled_at,
    )


def to_schema_snapshot(snap: DomainPortfolioSnapshot) -> PortfolioSnapshot:
    return PortfolioSnapshot(
        as_of=snap.as_of,
        cash_inr=float(snap.cash_inr),
        holdings_value_inr=float(snap.holdings_value_inr),
        equity_inr=float(snap.equity_inr),
        peak_equity_inr=float(snap.peak_equity_inr),
        day_start_equity_inr=float(snap.day_start_equity_inr),
        daily_pnl_pct=float(snap.daily_pnl_pct),
        drawdown_from_peak_pct=float(snap.drawdown_from_peak_pct),
        gross_exposure_pct=float(snap.gross_exposure_pct),
        positions=[
            Position(
                symbol=p.symbol,
                quantity=p.quantity,
                avg_price=float(p.avg_price),
                last_price=float(p.last_price),
                market_value=float(p.market_value),
                unrealized_pnl=float(p.unrealized_pnl),
                weight_pct=float(p.weight_pct),
            )
            for p in snap.positions
        ],
    )


def to_schema_kill_state(state: DomainKillSwitchState) -> KillSwitchState:
    return KillSwitchState(
        armed=state.armed,
        reason=state.reason,
        triggered_by=state.triggered_by,
        triggered_at=state.triggered_at,
        source=state.source,
        cancelled_pending_orders=state.cancelled_pending_orders,
        consecutive_errors=len(state.error_timestamps_mono),
        reset_at=state.reset_at,
        reset_by=state.reset_by,
    )


def to_schema_check_result(res: DomainOrderCheckResult) -> OrderCheckResult:
    return OrderCheckResult(allowed=res.allowed, reasons=res.reasons, checks=res.checks)


def audit_entry_to_dict(entry: AuditEntry) -> dict[str, Any]:
    return {
        "seq": entry.seq,
        "schema_version": entry.schema_version,
        "timestamp": entry.timestamp,
        "actor": entry.actor_id,
        "actor_role": entry.actor_role,
        "event_type": entry.event_type,
        "run_id": entry.run_id,
        "severity": entry.severity,
        "payload": entry.payload,
        "prev_hash": entry.prev_hash,
        "entry_hash": entry.entry_hash,
    }


def parse_signed_approval(
    payload: dict[str, Any],
    order: DomainOrderRequest,
) -> ApprovedOrder:
    """Parse an owner-signed Ed25519 approval envelope sent from outside the server."""
    approved_at = datetime.fromisoformat(str(payload["approved_at"]))
    valid_from = (
        datetime.fromisoformat(str(payload["valid_from"]))
        if payload.get("valid_from")
        else approved_at
    )
    return ApprovedOrder(
        approval_id=str(payload["approval_id"]),
        order=order,
        order_digest=str(payload["order_digest"]),
        approved_by=str(payload["approved_by"]),
        approved_at=approved_at,
        expires_at=datetime.fromisoformat(str(payload["expires_at"])),
        owner_signature=str(payload["owner_signature"]),
        mode=str(payload["mode"]),
        account=str(payload["account"]),
        valid_from=valid_from,
    )
