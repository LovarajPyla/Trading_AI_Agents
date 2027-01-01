"""Decimal-exact SQLite PaperBroker implementing BrokerPort (zero float math, zero test backdoors)."""

from __future__ import annotations

import sqlite3
import threading
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from uuid import uuid4

from trading_firm.domain.costs import compute_india_equity_costs_decimal, quantize_inr, resolve_cost_schedule
from trading_firm.domain.types import (
    BrokerOrderLookupResult,
    BrokerOrderStatus,
    CostSchedule,
    Fill,
    OrderRequest,
    OrderSide,
    PortfolioSnapshot,
    Position,
)
from trading_firm.ports.clock import ClockPort

_ZERO = Decimal("0")
_ONE = Decimal("1")
_HUNDRED = Decimal("100")
_TEN_THOUSAND = Decimal("10000")
_Q4 = Decimal("0.0001")


class DecimalPaperBroker:
    """Substitutable BrokerPort paper adapter storing all money columns as exact TEXT Decimals."""

    def __init__(
        self,
        *,
        db_path: Path,
        initial_capital_inr: Decimal,
        cost_schedules: tuple[CostSchedule, ...],
        clock: ClockPort,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initial_capital = quantize_inr(initial_capital_inr)
        self._schedules = cost_schedules
        self._clock = clock
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_schema(self) -> None:
        today = self._clock.now_utc().date().isoformat()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dec_paper_account (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    cash_inr TEXT NOT NULL,
                    peak_equity_inr TEXT NOT NULL,
                    day_date TEXT NOT NULL,
                    day_start_equity_inr TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dec_paper_positions (
                    symbol TEXT PRIMARY KEY,
                    quantity INTEGER NOT NULL,
                    avg_price TEXT NOT NULL,
                    last_price TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dec_paper_fills (
                    fill_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    requested_price TEXT NOT NULL,
                    fill_price TEXT NOT NULL,
                    notional_inr TEXT NOT NULL,
                    total_charges_inr TEXT NOT NULL,
                    slippage_bps TEXT NOT NULL,
                    filled_at TEXT NOT NULL
                )
                """
            )
            dups = conn.execute(
                """
                SELECT order_id, COUNT(*) AS cnt
                FROM dec_paper_fills
                GROUP BY order_id
                HAVING COUNT(*) > 1
                ORDER BY order_id
                """
            ).fetchall()
            if dups:
                details = ", ".join(f"{r['order_id']} (count={r['cnt']})" for r in dups)
                raise RuntimeError(
                    "Cannot apply UNIQUE index idx_dec_paper_fills_order_id on dec_paper_fills: "
                    f"found duplicate historical order_id row(s): {details}. "
                    "Remediation: back up the database, reconcile duplicate fills against broker statements, "
                    "deduplicate or archive offending rows in a reviewed migration, and restart."
                )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_dec_paper_fills_order_id ON dec_paper_fills (order_id)"
            )
            row = conn.execute("SELECT id FROM dec_paper_account WHERE id = 1").fetchone()
            if row is None:
                cap = str(self._initial_capital)
                conn.execute(
                    """
                    INSERT INTO dec_paper_account (id, cash_inr, peak_equity_inr, day_date, day_start_equity_inr)
                    VALUES (1, ?, ?, ?, ?)
                    """,
                    (cap, cap, today, cap),
                )

    def place_order(self, order: OrderRequest) -> Fill:
        now = self._clock.now_utc()
        schedule = resolve_cost_schedule(now.date(), self._schedules)
        slip_frac = schedule.slippage_bps / _TEN_THOUSAND
        if order.side == OrderSide.BUY:
            fill_price = quantize_inr(order.limit_price * (_ONE + slip_frac))
        else:
            fill_price = quantize_inr(order.limit_price * (_ONE - slip_frac))

        notional = quantize_inr(fill_price * Decimal(order.quantity))
        costs = compute_india_equity_costs_decimal(notional, order.side, schedule)
        charges_inr = quantize_inr(costs.total_charges)

        with self._lock, self._connect() as conn:
            acct = conn.execute("SELECT * FROM dec_paper_account WHERE id = 1").fetchone()
            cash = Decimal(str(acct["cash_inr"]))
            pos = conn.execute(
                "SELECT * FROM dec_paper_positions WHERE symbol = ?", (order.symbol,)
            ).fetchone()

            if order.side == OrderSide.BUY:
                debit = notional + charges_inr
                if debit > cash:
                    raise ValueError(f"Insufficient cash: need INR {debit}, have INR {cash}")
                new_cash = quantize_inr(cash - debit)
                old_qty = int(pos["quantity"]) if pos else 0
                old_avg = Decimal(str(pos["avg_price"])) if pos else _ZERO
                new_qty = old_qty + order.quantity
                new_avg = (
                    ((Decimal(old_qty) * old_avg) + (Decimal(order.quantity) * fill_price))
                    / Decimal(new_qty)
                ).quantize(_Q4, rounding=ROUND_HALF_UP)
                conn.execute(
                    """
                    INSERT INTO dec_paper_positions (symbol, quantity, avg_price, last_price)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(symbol) DO UPDATE SET
                        quantity = excluded.quantity,
                        avg_price = excluded.avg_price,
                        last_price = excluded.last_price
                    """,
                    (order.symbol, new_qty, str(new_avg), str(fill_price)),
                )
            else:
                old_qty = int(pos["quantity"]) if pos else 0
                if order.quantity > old_qty:
                    raise ValueError(f"Cannot sell {order.quantity} of {order.symbol}; only {old_qty} held")
                new_cash = quantize_inr(cash + (notional - charges_inr))
                new_qty = old_qty - order.quantity
                if new_qty == 0:
                    conn.execute("DELETE FROM dec_paper_positions WHERE symbol = ?", (order.symbol,))
                else:
                    conn.execute(
                        "UPDATE dec_paper_positions SET quantity = ?, last_price = ? WHERE symbol = ?",
                        (new_qty, str(fill_price), order.symbol),
                    )

            conn.execute(
                "UPDATE dec_paper_account SET cash_inr = ? WHERE id = 1", (str(new_cash),)
            )
            fill = Fill(
                fill_id=f"fill_{uuid4().hex[:12]}",
                order_id=order.order_id,
                symbol=order.symbol,
                side=order.side,
                quantity=order.quantity,
                requested_price=quantize_inr(order.limit_price),
                fill_price=fill_price,
                notional_inr=notional,
                total_charges_inr=charges_inr,
                slippage_bps=schedule.slippage_bps,
                filled_at=now,
            )
            conn.execute(
                """
                INSERT INTO dec_paper_fills (
                    fill_id, order_id, symbol, side, quantity, requested_price,
                    fill_price, notional_inr, total_charges_inr, slippage_bps, filled_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fill.fill_id,
                    fill.order_id,
                    fill.symbol,
                    fill.side.value,
                    fill.quantity,
                    str(fill.requested_price),
                    str(fill.fill_price),
                    str(fill.notional_inr),
                    str(fill.total_charges_inr),
                    str(fill.slippage_bps),
                    fill.filled_at.isoformat(),
                ),
            )
        return fill

    def cancel_all_open(self) -> int:
        # Paper fills are immediate; live adapters cancel working broker orders.
        return 0

    def get_snapshot(
        self, latest_prices: dict[str, Decimal] | None = None
    ) -> PortfolioSnapshot:
        now = self._clock.now_utc()
        today = now.date().isoformat()
        with self._lock, self._connect() as conn:
            acct = conn.execute("SELECT * FROM dec_paper_account WHERE id = 1").fetchone()
            rows = conn.execute("SELECT * FROM dec_paper_positions ORDER BY symbol").fetchall()

            cash = Decimal(str(acct["cash_inr"]))
            holdings = _ZERO
            raw_positions: list[tuple[str, int, Decimal, Decimal, Decimal]] = []
            for r in rows:
                sym = str(r["symbol"])
                qty = int(r["quantity"])
                avg_px = Decimal(str(r["avg_price"]))
                px = (latest_prices or {}).get(sym, Decimal(str(r["last_price"])))
                mv = quantize_inr(Decimal(qty) * px)
                holdings += mv
                raw_positions.append((sym, qty, avg_px, px, mv))

            equity = quantize_inr(cash + holdings)
            peak = max(Decimal(str(acct["peak_equity_inr"])), equity)
            day_date = str(acct["day_date"])
            day_start = Decimal(str(acct["day_start_equity_inr"]))
            if day_date != today:
                day_date = today
                day_start = equity

            conn.execute(
                """
                UPDATE dec_paper_account
                SET peak_equity_inr = ?, day_date = ?, day_start_equity_inr = ?
                WHERE id = 1
                """,
                (str(peak), day_date, str(day_start)),
            )

        positions = tuple(
            Position(
                symbol=sym,
                quantity=qty,
                avg_price=quantize_inr(avg_px),
                last_price=quantize_inr(px),
                market_value=mv,
                unrealized_pnl=quantize_inr((px - avg_px) * Decimal(qty)),
                weight_pct=((mv / equity) * _HUNDRED).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if equity > _ZERO
                else _ZERO,
            )
            for sym, qty, avg_px, px, mv in raw_positions
        )

        daily_pnl_pct = (
            ((equity - day_start) / day_start) * _HUNDRED
        ).quantize(_Q4, rounding=ROUND_HALF_UP) if day_start > _ZERO else _ZERO
        drawdown_pct = (
            ((peak - equity) / peak) * _HUNDRED
        ).quantize(_Q4, rounding=ROUND_HALF_UP) if peak > _ZERO else _ZERO
        gross_exposure_pct = (
            (holdings / equity) * _HUNDRED
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if equity > _ZERO else _ZERO

        return PortfolioSnapshot(
            as_of=now,
            cash_inr=quantize_inr(cash),
            holdings_value_inr=quantize_inr(holdings),
            equity_inr=equity,
            peak_equity_inr=quantize_inr(peak),
            day_start_equity_inr=quantize_inr(day_start),
            daily_pnl_pct=daily_pnl_pct,
            drawdown_from_peak_pct=drawdown_pct,
            gross_exposure_pct=gross_exposure_pct,
            positions=positions,
        )

    def get_fills(self, limit: int = 100) -> list[Fill]:
        from datetime import datetime

        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM dec_paper_fills ORDER BY filled_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            Fill(
                fill_id=str(r["fill_id"]),
                order_id=str(r["order_id"]),
                symbol=str(r["symbol"]),
                side=OrderSide(str(r["side"])),
                quantity=int(r["quantity"]),
                requested_price=Decimal(str(r["requested_price"])),
                fill_price=Decimal(str(r["fill_price"])),
                notional_inr=Decimal(str(r["notional_inr"])),
                total_charges_inr=Decimal(str(r["total_charges_inr"])),
                slippage_bps=Decimal(str(r["slippage_bps"])),
                filled_at=datetime.fromisoformat(str(r["filled_at"])),
            )
            for r in rows
        ]

    def get_order_status(self, order_id: str) -> BrokerOrderLookupResult:
        """Authoritative lookup by order_id directly against dec_paper_fills (no limit cap, F5)."""
        from datetime import datetime

        with self._connect() as conn:
            r = conn.execute(
                "SELECT * FROM dec_paper_fills WHERE order_id = ?", (order_id,)
            ).fetchone()
        if r is None:
            return BrokerOrderLookupResult(
                order_id=order_id,
                status=BrokerOrderStatus.NOT_FOUND,
                reason="no_fill_row_for_order_id",
            )
        fill = Fill(
            fill_id=str(r["fill_id"]),
            order_id=str(r["order_id"]),
            symbol=str(r["symbol"]),
            side=OrderSide(str(r["side"])),
            quantity=int(r["quantity"]),
            requested_price=Decimal(str(r["requested_price"])),
            fill_price=Decimal(str(r["fill_price"])),
            notional_inr=Decimal(str(r["notional_inr"])),
            total_charges_inr=Decimal(str(r["total_charges_inr"])),
            slippage_bps=Decimal(str(r["slippage_bps"])),
            filled_at=datetime.fromisoformat(str(r["filled_at"])),
        )
        return BrokerOrderLookupResult(
            order_id=order_id,
            status=BrokerOrderStatus.FILLED,
            fill=fill,
            reason="fill_found",
        )

    def apply_corporate_action(self, action: object) -> bool:
        """Apply a verified corporate action (split, bonus, symbol change) to held positions atomically."""
        from trading_firm.domain.corporate_actions import (
            CorporateActionRecord,
            apply_action_to_position,
        )

        if not isinstance(action, CorporateActionRecord):
            raise TypeError("action must be a CorporateActionRecord")
        now = self._clock.now_utc()
        sym = action.symbol.upper()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dec_paper_ca_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    applied_at TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    new_symbol TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    old_quantity INTEGER NOT NULL,
                    new_quantity INTEGER NOT NULL,
                    old_avg_price TEXT NOT NULL,
                    new_avg_price TEXT NOT NULL,
                    reason TEXT NOT NULL
                )
                """
            )
            row = conn.execute(
                "SELECT * FROM dec_paper_positions WHERE symbol = ?", (sym,)
            ).fetchone()
            if row is None or int(row["quantity"]) == 0:
                return False
            old_qty = int(row["quantity"])
            old_avg = Decimal(str(row["avg_price"]))
            old_last = Decimal(str(row["last_price"]))
            adj = apply_action_to_position(
                symbol=sym, quantity=old_qty, avg_cost=old_avg, action=action
            )
            # Adjust last mark price proportionally for splits/bonuses so equity stays continuous.
            if old_qty > 0 and adj.quantity > 0:
                new_last = quantize_inr(old_last * Decimal(old_qty) / Decimal(adj.quantity))
            else:
                new_last = old_last
            if adj.new_symbol != sym:
                conn.execute("DELETE FROM dec_paper_positions WHERE symbol = ?", (sym,))
            conn.execute(
                """
                INSERT INTO dec_paper_positions (symbol, quantity, avg_price, last_price)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    quantity = excluded.quantity,
                    avg_price = excluded.avg_price,
                    last_price = excluded.last_price
                """,
                (adj.new_symbol, adj.quantity, str(quantize_inr(adj.avg_cost)), str(new_last)),
            )
            conn.execute(
                """
                INSERT INTO dec_paper_ca_events (
                    applied_at, symbol, new_symbol, action_type,
                    old_quantity, new_quantity, old_avg_price, new_avg_price, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now.isoformat(),
                    sym,
                    adj.new_symbol,
                    action.action_type.value,
                    old_qty,
                    adj.quantity,
                    str(old_avg),
                    str(quantize_inr(adj.avg_cost)),
                    adj.reason,
                ),
            )
            return adj.applied
