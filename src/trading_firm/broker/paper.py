"""Persistent SQLite Paper Broker simulating Indian cash equity delivery fills and charges."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from trading_firm.config import CostModelConfig
from trading_firm.models.schemas import (
    FillReport,
    OrderRequest,
    OrderSide,
    PortfolioSnapshot,
    Position,
)
from trading_firm.strategy.costs import compute_india_equity_costs


class PaperBroker:
    def __init__(
        self,
        db_path: Path,
        initial_capital_inr: float,
        cost_config: CostModelConfig,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.initial_capital_inr = float(initial_capital_inr)
        self.cost_config = cost_config
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_schema(self) -> None:
        today = datetime.now(timezone.utc).date().isoformat()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_account (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    cash_inr REAL NOT NULL,
                    peak_equity_inr REAL NOT NULL,
                    day_date TEXT NOT NULL,
                    day_start_equity_inr REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_positions (
                    symbol TEXT PRIMARY KEY,
                    quantity INTEGER NOT NULL,
                    avg_price REAL NOT NULL,
                    last_price REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_fills (
                    fill_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    requested_price REAL NOT NULL,
                    fill_price REAL NOT NULL,
                    notional_inr REAL NOT NULL,
                    total_charges_inr REAL NOT NULL,
                    slippage_bps REAL NOT NULL,
                    filled_at TEXT NOT NULL
                )
                """
            )
            row = conn.execute("SELECT id FROM paper_account WHERE id = 1").fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO paper_account (id, cash_inr, peak_equity_inr, day_date, day_start_equity_inr)
                    VALUES (1, ?, ?, ?, ?)
                    """,
                    (self.initial_capital_inr, self.initial_capital_inr, today, self.initial_capital_inr),
                )

    def place_order(self, order: OrderRequest) -> FillReport:
        slip_frac = self.cost_config.slippage_bps / 10_000.0
        if order.side == OrderSide.BUY:
            fill_price = round(order.limit_price * (1.0 + slip_frac), 2)
        else:
            fill_price = round(order.limit_price * (1.0 - slip_frac), 2)

        notional = round(fill_price * order.quantity, 2)
        costs = compute_india_equity_costs(notional, order.side, self.cost_config)
        filled_at = datetime.now(timezone.utc)

        with self._lock, self._connect() as conn:
            acct = conn.execute("SELECT * FROM paper_account WHERE id = 1").fetchone()
            cash = float(acct["cash_inr"])
            pos = conn.execute(
                "SELECT * FROM paper_positions WHERE symbol = ?", (order.symbol,)
            ).fetchone()

            if order.side == OrderSide.BUY:
                total_debit = notional + costs.total_charges
                if total_debit > cash + 1e-2:
                    raise ValueError(
                        f"PaperBroker insufficient cash: need INR {total_debit:,.2f}, have INR {cash:,.2f}"
                    )
                new_cash = cash - total_debit
                old_qty = int(pos["quantity"]) if pos else 0
                old_avg = float(pos["avg_price"]) if pos else 0.0
                new_qty = old_qty + order.quantity
                new_avg = ((old_qty * old_avg) + (order.quantity * fill_price)) / new_qty
                conn.execute(
                    """
                    INSERT INTO paper_positions (symbol, quantity, avg_price, last_price)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(symbol) DO UPDATE SET
                        quantity = excluded.quantity,
                        avg_price = excluded.avg_price,
                        last_price = excluded.last_price
                    """,
                    (order.symbol, new_qty, round(new_avg, 4), fill_price),
                )
            else:
                old_qty = int(pos["quantity"]) if pos else 0
                if order.quantity > old_qty:
                    raise ValueError(
                        f"PaperBroker cannot sell {order.quantity} of {order.symbol}; only {old_qty} held"
                    )
                new_cash = cash + (notional - costs.total_charges)
                new_qty = old_qty - order.quantity
                if new_qty == 0:
                    conn.execute("DELETE FROM paper_positions WHERE symbol = ?", (order.symbol,))
                else:
                    conn.execute(
                        "UPDATE paper_positions SET quantity = ?, last_price = ? WHERE symbol = ?",
                        (new_qty, fill_price, order.symbol),
                    )

            conn.execute("UPDATE paper_account SET cash_inr = ? WHERE id = 1", (round(new_cash, 2),))
            fill = FillReport(
                order_id=order.order_id,
                symbol=order.symbol,
                side=order.side,
                quantity=order.quantity,
                requested_price=order.limit_price,
                fill_price=fill_price,
                notional_inr=notional,
                total_charges_inr=costs.total_charges,
                slippage_bps=self.cost_config.slippage_bps,
                filled_at=filled_at,
            )
            conn.execute(
                """
                INSERT INTO paper_fills (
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
                    fill.requested_price,
                    fill.fill_price,
                    fill.notional_inr,
                    fill.total_charges_inr,
                    fill.slippage_bps,
                    fill.filled_at.isoformat(),
                ),
            )
        return fill

    def mark_to_market(self, latest_prices: dict[str, float]) -> None:
        with self._lock, self._connect() as conn:
            for sym, px in latest_prices.items():
                if px > 0:
                    conn.execute(
                        "UPDATE paper_positions SET last_price = ? WHERE symbol = ?",
                        (float(px), sym),
                    )

    def set_account_state_for_test(
        self,
        *,
        cash_inr: float | None = None,
        peak_equity_inr: float | None = None,
        day_start_equity_inr: float | None = None,
    ) -> None:
        """Helper used exclusively by risk tests to simulate drawdown or daily loss breaches."""
        with self._lock, self._connect() as conn:
            if cash_inr is not None:
                conn.execute("UPDATE paper_account SET cash_inr = ? WHERE id = 1", (cash_inr,))
            if peak_equity_inr is not None:
                conn.execute(
                    "UPDATE paper_account SET peak_equity_inr = ? WHERE id = 1", (peak_equity_inr,)
                )
            if day_start_equity_inr is not None:
                conn.execute(
                    "UPDATE paper_account SET day_start_equity_inr = ? WHERE id = 1",
                    (day_start_equity_inr,),
                )

    def get_portfolio_snapshot(self, latest_prices: dict[str, float] | None = None) -> PortfolioSnapshot:
        today = datetime.now(timezone.utc).date().isoformat()
        with self._lock, self._connect() as conn:
            acct = conn.execute("SELECT * FROM paper_account WHERE id = 1").fetchone()
            rows = conn.execute("SELECT * FROM paper_positions ORDER BY symbol").fetchall()

            cash = float(acct["cash_inr"])
            holdings = 0.0
            positions: list[Position] = []
            for r in rows:
                sym = r["symbol"]
                qty = int(r["quantity"])
                avg_px = float(r["avg_price"])
                px = float((latest_prices or {}).get(sym, r["last_price"]))
                mv = qty * px
                holdings += mv
                positions.append(
                    Position(
                        symbol=sym,
                        quantity=qty,
                        avg_price=round(avg_px, 2),
                        last_price=round(px, 2),
                        market_value=round(mv, 2),
                        unrealized_pnl=round((px - avg_px) * qty, 2),
                    )
                )

            equity = cash + holdings
            peak = max(float(acct["peak_equity_inr"]), equity)
            day_date = acct["day_date"]
            day_start = float(acct["day_start_equity_inr"])
            if day_date != today:
                day_date = today
                day_start = equity

            conn.execute(
                """
                UPDATE paper_account
                SET peak_equity_inr = ?, day_date = ?, day_start_equity_inr = ?
                WHERE id = 1
                """,
                (peak, day_date, day_start),
            )

        for p in positions:
            p.weight_pct = round((p.market_value / equity * 100.0) if equity > 0 else 0.0, 2)

        daily_pnl_pct = ((equity - day_start) / day_start * 100.0) if day_start > 0 else 0.0
        drawdown_pct = ((peak - equity) / peak * 100.0) if peak > 0 else 0.0
        gross_exposure_pct = (holdings / equity * 100.0) if equity > 0 else 0.0

        return PortfolioSnapshot(
            cash_inr=round(cash, 2),
            holdings_value_inr=round(holdings, 2),
            equity_inr=round(equity, 2),
            peak_equity_inr=round(peak, 2),
            day_start_equity_inr=round(day_start, 2),
            daily_pnl_pct=round(daily_pnl_pct, 4),
            drawdown_from_peak_pct=round(drawdown_pct, 4),
            gross_exposure_pct=round(gross_exposure_pct, 2),
            positions=positions,
        )

    def get_fills(self, limit: int = 100) -> list[FillReport]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM paper_fills ORDER BY filled_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            FillReport(
                fill_id=r["fill_id"],
                order_id=r["order_id"],
                symbol=r["symbol"],
                side=OrderSide(r["side"]),
                quantity=int(r["quantity"]),
                requested_price=float(r["requested_price"]),
                fill_price=float(r["fill_price"]),
                notional_inr=float(r["notional_inr"]),
                total_charges_inr=float(r["total_charges_inr"]),
                slippage_bps=float(r["slippage_bps"]),
                filled_at=datetime.fromisoformat(r["filled_at"]),
            )
            for r in rows
        ]
