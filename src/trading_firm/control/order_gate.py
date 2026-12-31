"""Deterministic Order Gate — the ONLY component allowed to hold a broker handle.

No LLM agent (not even the CEO) ever touches the broker directly.
Every order passes deterministic risk, sanity, rate, duplicate, and kill-switch checks.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import UTC, datetime

from trading_firm.broker.base import BrokerAdapter
from trading_firm.config import RiskLimitsConfig
from trading_firm.control.audit_log import AuditLog
from trading_firm.control.kill_switch import KillSwitch
from trading_firm.models.permissions import PermissionAction, require_permission
from trading_firm.models.schemas import (
    ActorType,
    FillReport,
    InstrumentType,
    OrderCheckResult,
    OrderRequest,
    OrderSide,
    PortfolioSnapshot,
)


class OrderRejectedError(RuntimeError):
    """Raised when the deterministic Order Gate blocks an order."""

    def __init__(self, result: OrderCheckResult) -> None:
        self.result = result
        super().__init__(f"Order rejected by Order Gate: {'; '.join(result.reasons)}")


class OrderGate:
    """Plain deterministic Python code enforcing risk limits and holding the ONLY broker handle."""

    def __init__(
        self,
        broker: BrokerAdapter,
        kill_switch: KillSwitch,
        audit_log: AuditLog,
        limits: RiskLimitsConfig,
        known_symbols: set[str] | None = None,
    ) -> None:
        self._broker = broker  # Private! Never expose to agents.
        self.kill_switch = kill_switch
        self.audit_log = audit_log
        self.limits = limits
        self.known_symbols: set[str] = set(known_symbols or ())
        self._lock = threading.Lock()
        self._seen_idempotency_keys: set[str] = set()
        self._recent_order_timestamps: deque[float] = deque()
        self._daily_order_count = 0
        self._day = datetime.now(UTC).date().isoformat()

    def register_symbols(self, symbols: set[str]) -> None:
        with self._lock:
            self.known_symbols.update(symbols)

    def _roll_day_if_needed(self) -> None:
        today = datetime.now(UTC).date().isoformat()
        if today != self._day:
            self._day = today
            self._daily_order_count = 0

    def get_portfolio_snapshot(self, latest_prices: dict[str, float] | None = None) -> PortfolioSnapshot:
        """Read-only portfolio view safe to expose to agents and UI."""
        return self._broker.get_portfolio_snapshot(latest_prices)

    def get_fills(self, limit: int = 100) -> list[FillReport]:
        """Read-only fill history view safe to expose to UI without leaking the broker handle."""
        return self._broker.get_fills(limit=limit)

    def reconcile(self, expected_positions: dict[str, int]) -> tuple[bool, list[str]]:
        """Reconcile internal expected positions against broker ledger."""
        snap = self._broker.get_portfolio_snapshot()
        actual = {p.symbol: p.quantity for p in snap.positions if p.quantity != 0}
        mismatches: list[str] = []
        for sym in sorted(set(actual) | set(expected_positions)):
            if actual.get(sym, 0) != expected_positions.get(sym, 0):
                mismatches.append(f"{sym}: expected {expected_positions.get(sym, 0)}, broker has {actual.get(sym, 0)}")
        ok = not mismatches
        self.audit_log.append(
            ActorType.CONTROL_LAYER,
            "position_reconciliation",
            {"ok": ok, "mismatches": mismatches},
            severity="INFO" if ok else "CRITICAL",
        )
        if not ok:
            self.kill_switch.trigger(
                ActorType.CONTROL_LAYER,
                f"Auto-tripped on position mismatch: {'; '.join(mismatches)}",
                source="auto_risk",
            )
        return ok, mismatches

    def validate(
        self,
        order: OrderRequest,
        *,
        owner_approved: bool = False,
        latest_prices: dict[str, float] | None = None,
        now: datetime | None = None,
        auto_trip_on_breach: bool = True,
    ) -> OrderCheckResult:
        """Evaluate every deterministic risk and sanity check without executing."""
        now_dt = now or datetime.now(UTC)
        checks: dict[str, bool] = {}
        reasons: list[str] = []

        # 1. Kill switch check FIRST (fail-closed)
        ks_state = self.kill_switch.get_state()
        checks["kill_switch_disarmed"] = not ks_state.armed
        if ks_state.armed:
            reasons.append(f"Kill switch is ARMED: {ks_state.reason}")

        # 2. Owner approval check
        if self.limits.require_owner_approval:
            checks["owner_approved"] = owner_approved
            if not owner_approved:
                reasons.append("Owner approval is required before execution")
        else:
            checks["owner_approved"] = True

        # 3. Cash equities only (no F&O in V1)
        is_cash = order.instrument_type == InstrumentType.EQUITY_CASH
        checks["instrument_allowed"] = is_cash or self.limits.allow_fno
        if not checks["instrument_allowed"]:
            reasons.append(f"Instrument type {order.instrument_type.value} blocked (no F&O in V1)")

        # 4. Known symbol check
        checks["known_symbol"] = not self.known_symbols or (order.symbol in self.known_symbols)
        if not checks["known_symbol"]:
            reasons.append(f"Unknown symbol '{order.symbol}' not in approved universe")

        # 5. Positive quantity & prices
        checks["positive_qty_price"] = order.quantity > 0 and order.limit_price > 0 and order.last_price > 0
        if not checks["positive_qty_price"]:
            reasons.append("Quantity, limit price, and last price must all be positive")

        # 6. Stale data check
        age_sec = (now_dt - order.data_timestamp.astimezone(UTC)).total_seconds()
        checks["fresh_data"] = age_sec <= self.limits.max_data_age_seconds
        if not checks["fresh_data"]:
            msg = f"Stale market data for {order.symbol} ({age_sec:.0f}s old > {self.limits.max_data_age_seconds}s)"
            reasons.append(msg)
            if auto_trip_on_breach:
                self.kill_switch.trigger(ActorType.CONTROL_LAYER, f"Auto-tripped: {msg}", source="auto_risk")

        # 7. Price sanity check (limit price vs last price)
        if order.last_price > 0:
            dev_pct = abs(order.limit_price - order.last_price) / order.last_price * 100.0
            checks["price_sanity"] = dev_pct <= float(self.limits.max_price_deviation_pct)
            if not checks["price_sanity"]:
                reasons.append(
                    f"Price deviation {dev_pct:.2f}% exceeds limit {float(self.limits.max_price_deviation_pct):.2f}%"
                )
        else:
            checks["price_sanity"] = False

        # 8. Duplicate / idempotency check
        with self._lock:
            self._roll_day_if_needed()
            is_dup = order.idempotency_key in self._seen_idempotency_keys
            checks["not_duplicate"] = not is_dup
            if is_dup:
                reasons.append(f"Duplicate order idempotency_key '{order.idempotency_key}'")

            # 9. Rate limits (OPS + daily)
            mono_now = time.monotonic()
            while self._recent_order_timestamps and mono_now - self._recent_order_timestamps[0] > 1.0:
                self._recent_order_timestamps.popleft()
            checks["rate_limit_ops"] = len(self._recent_order_timestamps) < self.limits.max_orders_per_second
            if not checks["rate_limit_ops"]:
                reasons.append(
                    f"Order rate exceeded ({self.limits.max_orders_per_second} orders/sec max)"
                )
            checks["rate_limit_daily"] = self._daily_order_count < self.limits.max_orders_per_day
            if not checks["rate_limit_daily"]:
                reasons.append(
                    f"Daily order cap exceeded ({self.limits.max_orders_per_day} orders/day max)"
                )

        # 10. Portfolio risk checks (loss caps, drawdown halt, position cap, leverage, risk per trade)
        snap = self._broker.get_portfolio_snapshot(latest_prices)
        equity = max(snap.equity_inr, 1.0)
        notional = order.quantity * order.limit_price

        # Drawdown halt (10% below peak)
        checks["drawdown_ok"] = snap.drawdown_from_peak_pct < float(self.limits.max_peak_drawdown_pct)
        if not checks["drawdown_ok"]:
            msg = (
                f"Peak drawdown {snap.drawdown_from_peak_pct:.2f}% >= "
                f"{float(self.limits.max_peak_drawdown_pct):.2f}% halt threshold"
            )
            reasons.append(msg)
            if auto_trip_on_breach:
                self.kill_switch.trigger(ActorType.CONTROL_LAYER, f"Auto-tripped: {msg}", source="auto_risk")

        # Daily loss cap blocks NEW BUYS (allows risk-reducing sells)
        if order.side == OrderSide.BUY:
            checks["daily_loss_ok"] = snap.daily_pnl_pct > -float(self.limits.max_daily_loss_pct)
            if not checks["daily_loss_ok"]:
                msg = (
                    f"Daily PnL {snap.daily_pnl_pct:.2f}% breached -"
                    f"{float(self.limits.max_daily_loss_pct):.2f}% buy halt"
                )
                reasons.append(msg)
                if auto_trip_on_breach:
                    self.kill_switch.trigger(ActorType.CONTROL_LAYER, f"Auto-tripped: {msg}", source="auto_risk")

            # Position concentration cap (<= 10% of equity)
            existing_pos = next((p for p in snap.positions if p.symbol == order.symbol), None)
            new_pos_value = (existing_pos.market_value if existing_pos else 0.0) + notional
            new_pos_pct = (new_pos_value / equity) * 100.0
            checks["position_cap_ok"] = new_pos_pct <= float(self.limits.max_position_pct) + 1e-6
            if not checks["position_cap_ok"]:
                reasons.append(
                    f"Position {order.symbol} would be {new_pos_pct:.2f}% > {float(self.limits.max_position_pct):.2f}% cap"
                )

            # No leverage / sufficient cash
            checks["no_leverage_ok"] = self.limits.allow_leverage or (notional <= snap.cash_inr + 1e-6)
            if not checks["no_leverage_ok"]:
                reasons.append(
                    f"Insufficient cash INR {snap.cash_inr:,.2f} for buy notional INR {notional:,.2f} (leverage disabled)"
                )

            # Risk per trade cap (<= 0.5% of equity)
            if order.stop_loss_price is not None and order.stop_loss_price < order.limit_price:
                risk_per_share = order.limit_price - order.stop_loss_price
                trade_risk_pct = (risk_per_share * order.quantity / equity) * 100.0
            else:
                # Default conservative 5% stop assumption when no explicit stop is supplied
                trade_risk_pct = (notional * 0.05 / equity) * 100.0
            checks["risk_per_trade_ok"] = trade_risk_pct <= float(self.limits.max_risk_per_trade_pct) + 1e-6
            if not checks["risk_per_trade_ok"]:
                reasons.append(
                    f"Risk per trade {trade_risk_pct:.2f}% exceeds {float(self.limits.max_risk_per_trade_pct):.2f}% cap"
                )
        else:
            # Sells must not short sell in V1 cash equities
            existing_pos = next((p for p in snap.positions if p.symbol == order.symbol), None)
            held_qty = existing_pos.quantity if existing_pos else 0
            checks["no_short_sell"] = order.quantity <= held_qty
            if not checks["no_short_sell"]:
                reasons.append(f"Cannot sell {order.quantity} of {order.symbol}; only {held_qty} held (no shorting)")
            checks["daily_loss_ok"] = True
            checks["position_cap_ok"] = True
            checks["no_leverage_ok"] = True
            checks["risk_per_trade_ok"] = True

        return OrderCheckResult(allowed=len(reasons) == 0, reasons=reasons, checks=checks)

    def execute(
        self,
        order: OrderRequest,
        *,
        owner_approved: bool,
        latest_prices: dict[str, float] | None = None,
    ) -> FillReport:
        """Validate against ALL deterministic rules, then route to the broker adapter."""
        result = self.validate(order, owner_approved=owner_approved, latest_prices=latest_prices)
        if not result.allowed:
            self.audit_log.append(
                ActorType.CONTROL_LAYER,
                "order_rejected",
                {
                    "order_id": order.order_id,
                    "symbol": order.symbol,
                    "side": order.side.value,
                    "quantity": order.quantity,
                    "reasons": result.reasons,
                    "checks": result.checks,
                },
                run_id=order.run_id,
                severity="WARNING",
            )
            raise OrderRejectedError(result)

        try:
            fill = self._broker.place_order(order)
        except Exception as exc:  # noqa: BLE001
            self.kill_switch.record_execution_error(str(exc), threshold=self.limits.auto_trip_on_error_count)
            raise

        with self._lock:
            self._roll_day_if_needed()
            self._seen_idempotency_keys.add(order.idempotency_key)
            self._recent_order_timestamps.append(time.monotonic())
            self._daily_order_count += 1

        self.kill_switch.clear_error_streak()
        self.audit_log.append(
            ActorType.CONTROL_LAYER,
            "order_executed",
            {
                "order_id": order.order_id,
                "fill_id": fill.fill_id,
                "symbol": fill.symbol,
                "side": fill.side.value,
                "quantity": fill.quantity,
                "requested_price": fill.requested_price,
                "fill_price": fill.fill_price,
                "charges_inr": fill.total_charges_inr,
                "slippage_bps": fill.slippage_bps,
            },
            run_id=order.run_id,
        )
        return fill

    def close_all_positions(
        self,
        actor: ActorType,
        confirmation: str,
        latest_prices: dict[str, float] | None = None,
    ) -> list[FillReport]:
        """Separate Owner-only confirmed emergency liquidation (NEVER triggered automatically by kill switch)."""
        require_permission(actor, PermissionAction.CLOSE_ALL_POSITIONS)
        if confirmation.strip() != "CONFIRM CLOSE ALL":
            raise ValueError("Explicit confirmation phrase 'CONFIRM CLOSE ALL' is required.")

        snap = self._broker.get_portfolio_snapshot(latest_prices)
        fills: list[FillReport] = []
        for pos in snap.positions:
            if pos.quantity <= 0:
                continue
            px = (latest_prices or {}).get(pos.symbol, pos.last_price)
            sell_order = OrderRequest(
                idempotency_key=f"closeall_{pos.symbol}_{int(time.time() * 1000)}",
                symbol=pos.symbol,
                side=OrderSide.SELL,
                quantity=pos.quantity,
                limit_price=px,
                last_price=px,
                reason="Owner-confirmed emergency Close All Positions",
                created_by=actor,
            )
            fill = self._broker.place_order(sell_order)
            fills.append(fill)

        self.audit_log.append(
            actor,
            "close_all_positions_executed",
            {"fills_count": len(fills), "symbols": [f.symbol for f in fills]},
            severity="CRITICAL",
        )
        return fills
