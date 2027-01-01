"""SQLite point-in-time market data store with immutable provenance metadata (no synthetic seeding)."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from trading_firm.domain.holdout import HoldoutGuard
from trading_firm.domain.market_data import (
    HONEST_BACKTEST_LIMITATIONS,
    ConstituentInterval,
    DataProvenance,
    OhlcvBar,
    compute_survivorship_report,
)


class MarketDataStore:
    """Stores prices, historical PIT index membership, benchmark, announcements, and provenance."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS prices (
                    date TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume INTEGER NOT NULL,
                    PRIMARY KEY (date, symbol)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS index_membership (
                    symbol TEXT NOT NULL,
                    start_date TEXT NOT NULL,
                    end_date TEXT NOT NULL,
                    sector TEXT NOT NULL DEFAULT 'Unknown',
                    PRIMARY KEY (symbol, start_date)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS benchmark (
                    date TEXT PRIMARY KEY,
                    close REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS announcements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    date TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    tone REAL NOT NULL,
                    veto INTEGER NOT NULL DEFAULT 0,
                    headline TEXT NOT NULL,
                    source TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dataset_provenance (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    source_name TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    retrieved_at TEXT NOT NULL,
                    adjustment_method TEXT NOT NULL,
                    license_note TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    is_official INTEGER NOT NULL,
                    is_synthetic INTEGER NOT NULL
                )
                """
            )

    def has_data(self) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM prices").fetchone()
        return bool(row and row["c"] > 0)

    def set_provenance(self, provenance: DataProvenance) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO dataset_provenance (
                    id, source_name, source_url, retrieved_at, adjustment_method,
                    license_note, content_hash, is_official, is_synthetic
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    source_name = excluded.source_name,
                    source_url = excluded.source_url,
                    retrieved_at = excluded.retrieved_at,
                    adjustment_method = excluded.adjustment_method,
                    license_note = excluded.license_note,
                    content_hash = excluded.content_hash,
                    is_official = excluded.is_official,
                    is_synthetic = excluded.is_synthetic
                """,
                (
                    provenance.source_name,
                    provenance.source_url,
                    provenance.retrieved_at.isoformat(),
                    provenance.adjustment_method,
                    provenance.license_note,
                    provenance.content_hash,
                    1 if provenance.is_official else 0,
                    1 if provenance.is_synthetic else 0,
                ),
            )

    def get_provenance(self) -> DataProvenance | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM dataset_provenance WHERE id = 1").fetchone()
        if row is None:
            return None
        return DataProvenance(
            source_name=str(row["source_name"]),
            source_url=str(row["source_url"]),
            retrieved_at=datetime.fromisoformat(str(row["retrieved_at"])),
            adjustment_method=str(row["adjustment_method"]),
            license_note=str(row["license_note"]),
            content_hash=str(row["content_hash"]),
            is_official=bool(row["is_official"]),
            is_synthetic=bool(row["is_synthetic"]),
        )

    def load_ohlcv_bars(
        self,
        bars: Sequence[OhlcvBar],
        provenance: DataProvenance,
        *,
        benchmark: pd.Series | None = None,
        membership_intervals: Sequence[ConstituentInterval] | None = None,
    ) -> None:
        """Persist validated real OHLCV bars and their DataProvenance metadata."""
        with self._lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO prices (date, symbol, open, high, low, close, volume)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        b.trade_date.isoformat(),
                        b.symbol,
                        float(b.open),
                        float(b.high),
                        float(b.low),
                        float(b.close),
                        b.volume,
                    )
                    for b in bars
                ],
            )
            if membership_intervals is not None:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO index_membership (symbol, start_date, end_date, sector)
                    VALUES (?, ?, ?, ?)
                    """,
                    [
                        (iv.symbol, iv.start_date.isoformat(), iv.end_date.isoformat(), iv.sector)
                        for iv in membership_intervals
                    ],
                )
            if benchmark is not None and not benchmark.empty:
                conn.executemany(
                    "INSERT OR REPLACE INTO benchmark (date, close) VALUES (?, ?)",
                    [(str(idx), float(val)) for idx, val in benchmark.items()],
                )
        self.set_provenance(provenance)

    def load_dataframes(
        self,
        prices_df: pd.DataFrame,
        membership_df: pd.DataFrame,
        benchmark: pd.Series,
        announcements: list[dict[str, Any]] | None = None,
        *,
        provenance: DataProvenance | None = None,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO prices (date, symbol, open, high, low, close, volume)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                list(
                    prices_df[["date", "symbol", "open", "high", "low", "close", "volume"]].itertuples(
                        index=False, name=None
                    )
                ),
            )
            conn.executemany(
                """
                INSERT OR REPLACE INTO index_membership (symbol, start_date, end_date, sector)
                VALUES (?, ?, ?, ?)
                """,
                list(
                    membership_df[["symbol", "start_date", "end_date", "sector"]].itertuples(
                        index=False, name=None
                    )
                ),
            )
            conn.executemany(
                "INSERT OR REPLACE INTO benchmark (date, close) VALUES (?, ?)",
                [(str(idx), float(val)) for idx, val in benchmark.items()],
            )
            if announcements:
                conn.execute("DELETE FROM announcements")
                conn.executemany(
                    """
                    INSERT INTO announcements (symbol, date, event_type, tone, veto, headline, source)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            a["symbol"],
                            a["date"],
                            a["event_type"],
                            float(a["tone"]),
                            1 if a.get("veto") else 0,
                            a["headline"],
                            a["source"],
                        )
                        for a in announcements
                    ],
                )
        if provenance is not None:
            self.set_provenance(provenance)

    def get_close_matrix(self, *, holdout_guard: HoldoutGuard | None = None) -> pd.DataFrame:
        with self._connect() as conn:
            if holdout_guard is not None:
                cutoff = holdout_guard.in_sample_cutoff_iso()
                df = pd.read_sql_query(
                    "SELECT date, symbol, close FROM prices WHERE date < ? ORDER BY date, symbol",
                    conn,
                    params=(cutoff,),
                )
            else:
                df = pd.read_sql_query("SELECT date, symbol, close FROM prices ORDER BY date, symbol", conn)
        if df.empty:
            return pd.DataFrame()
        piv = df.pivot(index="date", columns="symbol", values="close").sort_index()
        if holdout_guard is not None:
            holdout_guard.assert_in_sample_dates(piv.index.tolist())
        return piv

    def get_membership_df(self) -> pd.DataFrame:
        with self._connect() as conn:
            return pd.read_sql_query(
                "SELECT symbol, start_date, end_date, sector FROM index_membership ORDER BY symbol", conn
            )

    def get_benchmark(self, *, holdout_guard: HoldoutGuard | None = None) -> pd.Series:
        with self._connect() as conn:
            if holdout_guard is not None:
                cutoff = holdout_guard.in_sample_cutoff_iso()
                df = pd.read_sql_query(
                    "SELECT date, close FROM benchmark WHERE date < ? ORDER BY date",
                    conn,
                    params=(cutoff,),
                )
            else:
                df = pd.read_sql_query("SELECT date, close FROM benchmark ORDER BY date", conn)
        if df.empty:
            return pd.Series(dtype=float)
        ser = pd.Series(df["close"].to_numpy(dtype=float), index=df["date"].tolist(), name="NIFTY100_IDX")
        if holdout_guard is not None:
            holdout_guard.assert_in_sample_dates(ser.index.tolist())
        return ser

    def get_announcements(self, *, holdout_guard: HoldoutGuard | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if holdout_guard is not None:
                cutoff = holdout_guard.in_sample_cutoff_iso()
                rows = conn.execute(
                    "SELECT * FROM announcements WHERE date < ? ORDER BY date DESC, id ASC",
                    (cutoff,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM announcements ORDER BY date DESC, id ASC").fetchall()
        items = [
            {
                "id": r["id"],
                "symbol": r["symbol"],
                "date": r["date"],
                "event_type": r["event_type"],
                "tone": float(r["tone"]),
                "veto": bool(r["veto"]),
                "headline": r["headline"],
                "source": r["source"],
            }
            for r in rows
        ]
        if holdout_guard is not None:
            holdout_guard.assert_in_sample_dates([str(i["date"]) for i in items])
        return items

    def get_known_symbols(self) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT symbol FROM index_membership
                UNION
                SELECT DISTINCT symbol FROM prices
                """
            ).fetchall()
        return {str(r["symbol"]) for r in rows}

    def get_latest_prices(self) -> tuple[str, dict[str, float]]:
        with self._connect() as conn:
            row = conn.execute("SELECT MAX(date) AS max_d FROM prices").fetchone()
            if not row or not row["max_d"]:
                return "", {}
            max_d = str(row["max_d"])
            px_rows = conn.execute(
                "SELECT symbol, close FROM prices WHERE date = ?", (max_d,)
            ).fetchall()
        return max_d, {str(r["symbol"]): float(r["close"]) for r in px_rows}

    def get_active_members(self, as_of_date: str) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT symbol FROM index_membership
                WHERE start_date <= ? AND end_date >= ?
                """,
                (as_of_date, as_of_date),
            ).fetchall()
        return {str(r["symbol"]) for r in rows}

    def survivorship_warning(self) -> str:
        """Compute honest survivorship-bias warning from stored membership vs actual price rows."""
        mem = self.get_membership_df()
        if mem.empty:
            return "SURVIVORSHIP-BIAS WARNING: no point-in-time index membership intervals loaded."
        with self._connect() as conn:
            price_rows = conn.execute("SELECT symbol, date FROM prices").fetchall()
            day_rows = conn.execute("SELECT DISTINCT date FROM prices ORDER BY date").fetchall()
        intervals = [
            ConstituentInterval(
                symbol=str(r["symbol"]),
                start_date=date.fromisoformat(str(r["start_date"])),
                end_date=date.fromisoformat(str(r["end_date"])),
                sector=str(r["sector"]),
            )
            for _, r in mem.iterrows()
        ]
        avail = [(str(r["symbol"]), date.fromisoformat(str(r["date"]))) for r in price_rows]
        days = [date.fromisoformat(str(r["date"])) for r in day_rows]
        return compute_survivorship_report(intervals, avail, days).warning

    def summary(self) -> dict[str, Any]:
        close = self.get_close_matrix()
        latest_date, latest_prices = self.get_latest_prices()
        prov = self.get_provenance()
        prov_meta = (
            {
                "source_name": prov.source_name,
                "source_url": prov.source_url,
                "retrieved_at": prov.retrieved_at.isoformat(),
                "adjustment_method": prov.adjustment_method,
                "license_note": prov.license_note,
                "content_hash": prov.content_hash,
                "is_official": prov.is_official,
                "is_synthetic": prov.is_synthetic,
            }
            if prov is not None
            else {"source_name": "MISSING", "is_official": False, "is_synthetic": False}
        )
        return {
            "symbols_count": int(close.shape[1]) if not close.empty else 0,
            "trading_days": int(close.shape[0]) if not close.empty else 0,
            "start_date": str(close.index[0]) if not close.empty else "",
            "end_date": latest_date,
            "announcements_count": len(self.get_announcements()),
            "sample_prices": {k: latest_prices[k] for k in sorted(latest_prices)[:5]},
            "pit_membership_rows": int(len(self.get_membership_df())),
            "source_name": prov_meta["source_name"],
            "is_official": prov_meta["is_official"],
            "is_synthetic": prov_meta["is_synthetic"],
            "metadata": json.dumps(prov_meta),
            "survivorship_warning": self.survivorship_warning() if not close.empty else "",
            "limitations": list(HONEST_BACKTEST_LIMITATIONS),
        }
