"""SQLite point-in-time market data store with immutable provenance, corporate-action coverage,
ISIN-aware adjusted prices (separate from raw traded prices), and verified PIT membership."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

from trading_firm.domain.corporate_actions import (
    ActionCoverageRecord,
    AdjustedBar,
    CorporateActionRecord,
    CorporateActionType,
    CoverageEvidenceKind,
    JumpWaiver,
    PriceAdjustmentResult,
    RawBar,
    adjust_prices_strict,
    compute_actions_inputs_hash,
    compute_raw_inputs_hash,
)
from trading_firm.domain.holdout import HoldoutGuard
from trading_firm.domain.market_data import (
    HONEST_BACKTEST_LIMITATIONS,
    ConstituentInterval,
    DataProvenance,
    OhlcvBar,
    SurvivorshipReport,
    compute_survivorship_report,
)
from trading_firm.domain.membership import VerifiedConstituentInterval


class MarketDataStore:
    """Stores raw prices, adjusted prices, corporate actions/coverage, PIT membership, and provenance."""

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
                CREATE TABLE IF NOT EXISTS adjusted_prices (
                    date TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    canonical_id TEXT NOT NULL,
                    open TEXT NOT NULL,
                    high TEXT NOT NULL,
                    low TEXT NOT NULL,
                    close TEXT NOT NULL,
                    volume INTEGER NOT NULL,
                    adjustment_factor TEXT NOT NULL,
                    isin TEXT NOT NULL DEFAULT '',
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
                    isin TEXT NOT NULL DEFAULT '',
                    source_pdf_hash TEXT NOT NULL DEFAULT '',
                    reviewed_by TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (symbol, start_date)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS membership_meta (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    file_hash TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS corporate_actions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    isin TEXT NOT NULL DEFAULT '',
                    action_type TEXT NOT NULL,
                    ex_date TEXT,
                    record_date TEXT,
                    ratio_num TEXT,
                    ratio_den TEXT,
                    subscription_price TEXT,
                    cash_amount TEXT NOT NULL DEFAULT '0',
                    new_symbol TEXT,
                    new_isin TEXT,
                    source TEXT NOT NULL DEFAULT '',
                    retrieved_at TEXT,
                    content_hash TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS corporate_actions_coverage (
                    symbol TEXT NOT NULL,
                    start_date TEXT NOT NULL,
                    end_date TEXT NOT NULL,
                    row_count INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    retrieved_at TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    PRIMARY KEY (symbol, start_date, end_date)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS corporate_actions_meta (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    file_hash TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    adjustment_method TEXT NOT NULL,
                    updated_at TEXT NOT NULL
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
                    is_synthetic INTEGER NOT NULL,
                    close_methodology_notes_json TEXT NOT NULL DEFAULT '[]'
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS adjusted_prices_meta (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    raw_input_hash TEXT NOT NULL,
                    actions_input_hash TEXT NOT NULL,
                    adjustment_method TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jump_waivers (
                    symbol TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    approved_by TEXT NOT NULL,
                    signature TEXT NOT NULL,
                    waived_at TEXT NOT NULL,
                    PRIMARY KEY (symbol, trade_date)
                )
                """
            )
            # Lightweight forward-column checks for pre-Slice-6/6b local SQLite files
            px_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(prices)").fetchall()
            }
            for col in ("isin", "open_txt", "high_txt", "low_txt", "close_txt"):
                if col not in px_cols:
                    conn.execute(
                        f"ALTER TABLE prices ADD COLUMN {col} TEXT NOT NULL DEFAULT ''"
                    )
            bm_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(benchmark)").fetchall()
            }
            if "close_txt" not in bm_cols:
                conn.execute(
                    "ALTER TABLE benchmark ADD COLUMN close_txt TEXT NOT NULL DEFAULT ''"
                )
            dp_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(dataset_provenance)").fetchall()
            }
            if "close_methodology_notes_json" not in dp_cols:
                conn.execute(
                    "ALTER TABLE dataset_provenance ADD COLUMN close_methodology_notes_json TEXT NOT NULL DEFAULT '[]'"
                )
            im_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(index_membership)").fetchall()
            }
            for col in ("isin", "source_pdf_hash", "reviewed_by"):
                if col not in im_cols:
                    conn.execute(
                        f"ALTER TABLE index_membership ADD COLUMN {col} TEXT NOT NULL DEFAULT ''"
                    )
            cov_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(corporate_actions_coverage)").fetchall()
            }
            if "evidence_kind" not in cov_cols:
                conn.execute(
                    "ALTER TABLE corporate_actions_coverage ADD COLUMN evidence_kind TEXT NOT NULL DEFAULT 'OPERATOR_ASSERTION'"
                )
            if "receipt_hash" not in cov_cols:
                conn.execute(
                    "ALTER TABLE corporate_actions_coverage ADD COLUMN receipt_hash TEXT NOT NULL DEFAULT ''"
                )
        self.backfill_decimal_text_columns()

    def backfill_decimal_text_columns(self) -> None:
        """Idempotently backfill empty *_txt columns from legacy REAL columns without overwriting exact TEXT."""
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE prices
                SET open_txt = CASE WHEN open_txt = '' THEN CAST(open AS TEXT) ELSE open_txt END,
                    high_txt = CASE WHEN high_txt = '' THEN CAST(high AS TEXT) ELSE high_txt END,
                    low_txt = CASE WHEN low_txt = '' THEN CAST(low AS TEXT) ELSE low_txt END,
                    close_txt = CASE WHEN close_txt = '' THEN CAST(close AS TEXT) ELSE close_txt END
                WHERE open_txt = '' OR high_txt = '' OR low_txt = '' OR close_txt = ''
                """
            )
            conn.execute(
                """
                UPDATE benchmark
                SET close_txt = CAST(close AS TEXT)
                WHERE close_txt = ''
                """
            )

    def has_data(self) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM prices").fetchone()
        return bool(row and row["c"] > 0)

    def set_provenance(self, provenance: DataProvenance) -> None:
        notes_json = json.dumps(list(provenance.close_methodology_notes))
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO dataset_provenance (
                    id, source_name, source_url, retrieved_at, adjustment_method,
                    license_note, content_hash, is_official, is_synthetic,
                    close_methodology_notes_json
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    source_name = excluded.source_name,
                    source_url = excluded.source_url,
                    retrieved_at = excluded.retrieved_at,
                    adjustment_method = excluded.adjustment_method,
                    license_note = excluded.license_note,
                    content_hash = excluded.content_hash,
                    is_official = excluded.is_official,
                    is_synthetic = excluded.is_synthetic,
                    close_methodology_notes_json = excluded.close_methodology_notes_json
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
                    notes_json,
                ),
            )

    def get_provenance(self) -> DataProvenance | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM dataset_provenance WHERE id = 1").fetchone()
        if row is None:
            return None
        notes_raw = str(row["close_methodology_notes_json"] or "[]")
        notes = tuple(str(x) for x in json.loads(notes_raw))
        return DataProvenance(
            source_name=str(row["source_name"]),
            source_url=str(row["source_url"]),
            retrieved_at=datetime.fromisoformat(str(row["retrieved_at"])),
            adjustment_method=str(row["adjustment_method"]),
            license_note=str(row["license_note"]),
            content_hash=str(row["content_hash"]),
            is_official=bool(row["is_official"]),
            is_synthetic=bool(row["is_synthetic"]),
            close_methodology_notes=notes,
        )

    def load_ohlcv_bars(
        self,
        bars: Sequence[OhlcvBar],
        provenance: DataProvenance,
        *,
        benchmark: pd.Series | None = None,
        membership_intervals: Sequence[ConstituentInterval] | None = None,
        factor_tolerance_pct: Decimal = Decimal("15.0"),
        calendar: Any = None,
    ) -> None:
        """Persist raw OHLCV bars (exact Decimal TEXT + ISIN) and DataProvenance.

        If corporate actions have already been imported, ``adjusted_prices`` is
        immediately recomputed as a derived view so raw and adjusted max dates
        never diverge (F3).
        """
        with self._lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO prices (
                    date, symbol, open, high, low, close, volume,
                    isin, open_txt, high_txt, low_txt, close_txt
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        b.trade_date.isoformat(),
                        b.symbol.upper(),
                        float(b.open),
                        float(b.high),
                        float(b.low),
                        float(b.close),
                        b.volume,
                        b.isin.upper(),
                        str(b.open),
                        str(b.high),
                        str(b.low),
                        str(b.close),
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
                    "INSERT OR REPLACE INTO benchmark (date, close, close_txt) VALUES (?, ?, ?)",
                    [
                        (str(idx), float(Decimal(str(val))), str(Decimal(str(val))))
                        for idx, val in benchmark.items()
                    ],
                )
        self.set_provenance(provenance)
        if self.get_corporate_actions_meta() is not None:
            self.recompute_adjusted_prices(
                factor_tolerance_pct=factor_tolerance_pct,
                updated_at=provenance.retrieved_at,
                calendar=calendar,
            )

    def get_raw_ohlcv_bars(self, *, holdout_guard: HoldoutGuard | None = None) -> list[RawBar]:
        """Read raw OHLCV bars as exact Decimal values with real volume and ISIN (F4)."""
        with self._connect() as conn:
            if holdout_guard is not None:
                cutoff = holdout_guard.in_sample_cutoff_iso()
                rows = conn.execute(
                    """
                    SELECT date, symbol, isin, open, high, low, close,
                           open_txt, high_txt, low_txt, close_txt, volume
                    FROM prices WHERE date < ? ORDER BY date, symbol
                    """,
                    (cutoff,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT date, symbol, isin, open, high, low, close,
                           open_txt, high_txt, low_txt, close_txt, volume
                    FROM prices ORDER BY date, symbol
                    """
                ).fetchall()
        bars: list[RawBar] = []
        for r in rows:
            o_txt = str(r["open_txt"] or "").strip() or str(r["open"])
            h_txt = str(r["high_txt"] or "").strip() or str(r["high"])
            l_txt = str(r["low_txt"] or "").strip() or str(r["low"])
            c_txt = str(r["close_txt"] or "").strip() or str(r["close"])
            bars.append(
                RawBar(
                    trade_date=date.fromisoformat(str(r["date"])),
                    symbol=str(r["symbol"]).upper(),
                    open=Decimal(o_txt),
                    high=Decimal(h_txt),
                    low=Decimal(l_txt),
                    close=Decimal(c_txt),
                    volume=int(r["volume"]),
                    isin=str(r["isin"] or "").upper(),
                )
            )
        if holdout_guard is not None:
            holdout_guard.assert_in_sample_dates([b.trade_date.isoformat() for b in bars])
        return bars

    def get_adjusted_bars(self, *, holdout_guard: HoldoutGuard | None = None) -> list[AdjustedBar]:
        """Read derived adjusted_prices rows as exact Decimal AdjustedBar objects."""
        with self._connect() as conn:
            if holdout_guard is not None:
                cutoff = holdout_guard.in_sample_cutoff_iso()
                rows = conn.execute(
                    "SELECT * FROM adjusted_prices WHERE date < ? ORDER BY date, symbol",
                    (cutoff,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM adjusted_prices ORDER BY date, symbol").fetchall()
        bars = [
            AdjustedBar(
                trade_date=date.fromisoformat(str(r["date"])),
                symbol=str(r["symbol"]),
                canonical_id=str(r["canonical_id"]),
                open=Decimal(str(r["open"])),
                high=Decimal(str(r["high"])),
                low=Decimal(str(r["low"])),
                close=Decimal(str(r["close"])),
                volume=int(r["volume"]),
                adjustment_factor=Decimal(str(r["adjustment_factor"])),
                isin=str(r["isin"] or ""),
            )
            for r in rows
        ]
        if holdout_guard is not None:
            holdout_guard.assert_in_sample_dates([b.trade_date.isoformat() for b in bars])
        return bars

    def save_adjusted_bars(
        self,
        adjusted_bars: Sequence[AdjustedBar],
        *,
        raw_input_hash: str = "",
        actions_input_hash: str = "",
        adjustment_method: str = "",
        updated_at: datetime | None = None,
    ) -> None:
        if not raw_input_hash.strip():
            raise ValueError("save_adjusted_bars requires non-empty raw_input_hash metadata (F1)")
        if not actions_input_hash.strip():
            raise ValueError("save_adjusted_bars requires non-empty actions_input_hash metadata (F1)")
        if not adjustment_method.strip():
            raise ValueError("save_adjusted_bars requires non-empty adjustment_method metadata (F1)")
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM adjusted_prices")
            conn.executemany(
                """
                INSERT OR REPLACE INTO adjusted_prices (
                    date, symbol, canonical_id, open, high, low, close, volume, adjustment_factor, isin
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        b.trade_date.isoformat(),
                        b.symbol,
                        b.canonical_id,
                        str(b.open),
                        str(b.high),
                        str(b.low),
                        str(b.close),
                        b.volume,
                        str(b.adjustment_factor),
                        b.isin,
                    )
                    for b in adjusted_bars
                ],
            )
            ts = updated_at.isoformat() if updated_at is not None else ""
            conn.execute(
                """
                INSERT INTO adjusted_prices_meta (
                    id, raw_input_hash, actions_input_hash, adjustment_method, updated_at
                ) VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    raw_input_hash = excluded.raw_input_hash,
                    actions_input_hash = excluded.actions_input_hash,
                    adjustment_method = excluded.adjustment_method,
                    updated_at = excluded.updated_at
                """,
                (
                    raw_input_hash.strip(),
                    actions_input_hash.strip(),
                    adjustment_method.strip(),
                    ts,
                ),
            )

    def get_adjusted_prices_meta(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM adjusted_prices_meta WHERE id = 1").fetchone()
        return dict(row) if row is not None else None

    def recompute_adjusted_prices(
        self,
        *,
        factor_tolerance_pct: Decimal = Decimal("15.0"),
        include_dividends: bool = False,
        updated_at: datetime | None = None,
        calendar: Any = None,
    ) -> PriceAdjustmentResult:
        """Recompute derived ``adjusted_prices`` from exact raw bars + stored actions (F3)."""
        raw_bars = self.get_raw_ohlcv_bars()
        actions = self.get_corporate_actions()
        raw_hash = compute_raw_inputs_hash(raw_bars)
        act_hash = compute_actions_inputs_hash(actions)
        adj_res = adjust_prices_strict(
            raw_bars,
            actions,
            factor_tolerance_pct=factor_tolerance_pct,
            include_dividends=include_dividends,
            calendar=calendar,
        )
        self.save_adjusted_bars(
            adj_res.adjusted_bars,
            raw_input_hash=raw_hash,
            actions_input_hash=act_hash,
            adjustment_method=adj_res.adjustment_method,
            updated_at=updated_at,
        )
        return adj_res

    def save_jump_waiver(
        self,
        *,
        symbol: str,
        trade_date: date,
        reason: str,
        approved_by: str,
        signature: str,
        waived_at: datetime,
    ) -> JumpWaiver:
        """Persist a signed, audited waiver for a reviewed price jump (F2)."""
        if not approved_by.strip() or not signature.strip() or not reason.strip():
            raise ValueError("Jump waiver requires non-empty reason, approved_by, and signature")
        waiver = JumpWaiver(
            symbol=symbol.upper(),
            trade_date=trade_date,
            reason=reason.strip(),
            approved_by=approved_by.strip(),
            signature=signature.strip(),
            waived_at=waived_at,
        )
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO jump_waivers (
                    symbol, trade_date, reason, approved_by, signature, waived_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    waiver.symbol,
                    waiver.trade_date.isoformat(),
                    waiver.reason,
                    waiver.approved_by,
                    waiver.signature,
                    waiver.waived_at.isoformat(),
                ),
            )
        return waiver

    def get_jump_waivers(self) -> list[JumpWaiver]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM jump_waivers ORDER BY symbol, trade_date").fetchall()
        return [
            JumpWaiver(
                symbol=str(r["symbol"]).upper(),
                trade_date=date.fromisoformat(str(r["trade_date"])),
                reason=str(r["reason"]),
                approved_by=str(r["approved_by"]),
                signature=str(r["signature"]),
                waived_at=datetime.fromisoformat(str(r["waived_at"])),
            )
            for r in rows
        ]

    def get_members_in_range(self, start_date: date, end_date: date) -> list[str]:
        """Return symbols with membership intervals overlapping ``[start_date, end_date]`` (F5)."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT symbol FROM index_membership
                WHERE start_date <= ? AND end_date >= ?
                ORDER BY symbol
                """,
                (end_date.isoformat(), start_date.isoformat()),
            ).fetchall()
        return [str(r["symbol"]).upper() for r in rows]

    def get_adjusted_close_matrix(self, *, holdout_guard: HoldoutGuard | None = None) -> pd.DataFrame:
        with self._connect() as conn:
            if holdout_guard is not None:
                cutoff = holdout_guard.in_sample_cutoff_iso()
                df = pd.read_sql_query(
                    "SELECT date, symbol, close FROM adjusted_prices WHERE date < ? ORDER BY date, symbol",
                    conn,
                    params=(cutoff,),
                )
            else:
                df = pd.read_sql_query(
                    "SELECT date, symbol, close FROM adjusted_prices ORDER BY date, symbol", conn
                )
        if df.empty:
            return pd.DataFrame()
        df["close"] = df["close"].astype(float)
        piv = df.pivot(index="date", columns="symbol", values="close").sort_index()
        if holdout_guard is not None:
            holdout_guard.assert_in_sample_dates(piv.index.tolist())
        return piv

    def save_corporate_actions(
        self,
        actions: Sequence[CorporateActionRecord],
        coverage_records: Sequence[ActionCoverageRecord],
        *,
        file_hash: str,
        source_name: str,
        adjustment_method: str,
        updated_at: datetime,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO corporate_actions (
                    symbol, isin, action_type, ex_date, record_date,
                    ratio_num, ratio_den, subscription_price, cash_amount,
                    new_symbol, new_isin, source, retrieved_at, content_hash, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        a.symbol.upper(),
                        a.isin.upper(),
                        a.action_type.value,
                        a.ex_date.isoformat() if a.ex_date else None,
                        a.record_date.isoformat() if a.record_date else None,
                        str(a.ratio_num) if a.ratio_num is not None else None,
                        str(a.ratio_den) if a.ratio_den is not None else None,
                        str(a.subscription_price) if a.subscription_price is not None else None,
                        str(a.cash_amount),
                        a.new_symbol.upper() if a.new_symbol else None,
                        a.new_isin.upper() if a.new_isin else None,
                        a.source,
                        a.retrieved_at.isoformat() if a.retrieved_at else None,
                        a.content_hash,
                        a.note,
                    )
                    for a in actions
                ],
            )
            conn.executemany(
                """
                INSERT OR REPLACE INTO corporate_actions_coverage (
                    symbol, start_date, end_date, row_count, source, retrieved_at, content_hash,
                    evidence_kind, receipt_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        c.symbol.upper(),
                        c.start_date.isoformat(),
                        c.end_date.isoformat(),
                        c.row_count,
                        c.source,
                        c.retrieved_at.isoformat(),
                        c.content_hash,
                        c.evidence_kind.value,
                        c.receipt_hash,
                    )
                    for c in coverage_records
                ],
            )
            conn.execute(
                """
                INSERT INTO corporate_actions_meta (id, file_hash, source_name, adjustment_method, updated_at)
                VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    file_hash = excluded.file_hash,
                    source_name = excluded.source_name,
                    adjustment_method = excluded.adjustment_method,
                    updated_at = excluded.updated_at
                """,
                (file_hash, source_name, adjustment_method, updated_at.isoformat()),
            )

    def get_corporate_actions(self) -> list[CorporateActionRecord]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM corporate_actions ORDER BY id ASC").fetchall()
        return [
            CorporateActionRecord(
                symbol=str(r["symbol"]),
                isin=str(r["isin"]),
                action_type=CorporateActionType(str(r["action_type"])),
                ex_date=date.fromisoformat(str(r["ex_date"])) if r["ex_date"] else None,
                record_date=date.fromisoformat(str(r["record_date"])) if r["record_date"] else None,
                ratio_num=Decimal(str(r["ratio_num"])) if r["ratio_num"] is not None else None,
                ratio_den=Decimal(str(r["ratio_den"])) if r["ratio_den"] is not None else None,
                subscription_price=(
                    Decimal(str(r["subscription_price"]))
                    if r["subscription_price"] is not None
                    else None
                ),
                cash_amount=Decimal(str(r["cash_amount"])),
                new_symbol=str(r["new_symbol"]) if r["new_symbol"] else None,
                new_isin=str(r["new_isin"]) if r["new_isin"] else None,
                source=str(r["source"]),
                retrieved_at=datetime.fromisoformat(str(r["retrieved_at"])) if r["retrieved_at"] else None,
                content_hash=str(r["content_hash"]),
                note=str(r["note"]),
            )
            for r in rows
        ]

    def get_action_coverage(self) -> list[ActionCoverageRecord]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM corporate_actions_coverage ORDER BY symbol, start_date").fetchall()
        return [
            ActionCoverageRecord(
                symbol=str(r["symbol"]),
                start_date=date.fromisoformat(str(r["start_date"])),
                end_date=date.fromisoformat(str(r["end_date"])),
                row_count=int(r["row_count"]),
                source=str(r["source"]),
                retrieved_at=datetime.fromisoformat(str(r["retrieved_at"])),
                content_hash=str(r["content_hash"]),
                evidence_kind=CoverageEvidenceKind(
                    str(r["evidence_kind"] or CoverageEvidenceKind.OPERATOR_ASSERTION.value)
                ),
                receipt_hash=str(r["receipt_hash"] or ""),
            )
            for r in rows
        ]

    def get_corporate_actions_meta(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM corporate_actions_meta WHERE id = 1").fetchone()
        return dict(row) if row is not None else None

    def save_verified_membership(
        self,
        intervals: Sequence[VerifiedConstituentInterval],
        *,
        file_hash: str,
        source_name: str,
        updated_at: datetime,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM index_membership")
            conn.executemany(
                """
                INSERT OR REPLACE INTO index_membership (
                    symbol, start_date, end_date, sector, isin, source_pdf_hash, reviewed_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        iv.symbol.upper(),
                        iv.start_date.isoformat(),
                        iv.end_date.isoformat(),
                        iv.sector,
                        iv.isin.upper(),
                        iv.source_pdf_hash,
                        iv.reviewed_by,
                    )
                    for iv in intervals
                ],
            )
            conn.execute(
                """
                INSERT INTO membership_meta (id, file_hash, source_name, updated_at)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    file_hash = excluded.file_hash,
                    source_name = excluded.source_name,
                    updated_at = excluded.updated_at
                """,
                (file_hash, source_name, updated_at.isoformat()),
            )

    def get_verified_membership(self) -> list[VerifiedConstituentInterval]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM index_membership ORDER BY symbol, start_date").fetchall()
        return [
            VerifiedConstituentInterval(
                symbol=str(r["symbol"]),
                start_date=date.fromisoformat(str(r["start_date"])),
                end_date=date.fromisoformat(str(r["end_date"])),
                sector=str(r["sector"]),
                isin=str(r["isin"]),
                source_pdf_hash=str(r["source_pdf_hash"]),
                reviewed_by=str(r["reviewed_by"]),
            )
            for r in rows
        ]

    def get_membership_meta(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM membership_meta WHERE id = 1").fetchone()
        return dict(row) if row is not None else None

    def load_dataframes(
        self,
        prices_df: pd.DataFrame,
        membership_df: pd.DataFrame,
        benchmark: pd.Series,
        announcements: list[dict[str, Any]] | None = None,
        *,
        provenance: DataProvenance | None = None,
    ) -> None:
        px_rows = []
        for row in prices_df.itertuples(index=False):
            o_d = Decimal(str(row.open))
            h_d = Decimal(str(row.high))
            l_d = Decimal(str(row.low))
            c_d = Decimal(str(row.close))
            isin_s = str(getattr(row, "isin", "") or "").upper()
            px_rows.append(
                (
                    str(row.date),
                    str(row.symbol).upper(),
                    float(o_d),
                    float(h_d),
                    float(l_d),
                    float(c_d),
                    int(str(row.volume)),
                    isin_s,
                    str(o_d),
                    str(h_d),
                    str(l_d),
                    str(c_d),
                )
            )
        with self._lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO prices (
                    date, symbol, open, high, low, close, volume,
                    isin, open_txt, high_txt, low_txt, close_txt
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                px_rows,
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
                "INSERT OR REPLACE INTO benchmark (date, close, close_txt) VALUES (?, ?, ?)",
                [
                    (str(idx), float(Decimal(str(val))), str(Decimal(str(val))))
                    for idx, val in benchmark.items()
                ],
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

    def get_raw_date_bounds(self) -> tuple[date, date] | None:
        """Return exact (min_date, max_date) from prices without float conversion (F3)."""
        with self._connect() as conn:
            row = conn.execute("SELECT MIN(date) AS min_d, MAX(date) AS max_d FROM prices").fetchone()
        if row is None or not row["min_d"] or not row["max_d"]:
            return None
        return date.fromisoformat(str(row["min_d"])), date.fromisoformat(str(row["max_d"]))

    def get_close_matrix(self, *, holdout_guard: HoldoutGuard | None = None) -> pd.DataFrame:
        with self._connect() as conn:
            if holdout_guard is not None:
                cutoff = holdout_guard.in_sample_cutoff_iso()
                df = pd.read_sql_query(
                    "SELECT date, symbol, CASE WHEN close_txt != '' THEN close_txt ELSE CAST(close AS TEXT) END AS close FROM prices WHERE date < ? ORDER BY date, symbol",
                    conn,
                    params=(cutoff,),
                )
            else:
                df = pd.read_sql_query(
                    "SELECT date, symbol, CASE WHEN close_txt != '' THEN close_txt ELSE CAST(close AS TEXT) END AS close FROM prices ORDER BY date, symbol",
                    conn,
                )
        if df.empty:
            return pd.DataFrame()
        df["close"] = df["close"].astype(float)
        piv = df.pivot(index="date", columns="symbol", values="close").sort_index()
        if holdout_guard is not None:
            holdout_guard.assert_in_sample_dates(piv.index.tolist())
        return piv

    def get_membership_df(self) -> pd.DataFrame:
        with self._connect() as conn:
            return pd.read_sql_query(
                "SELECT symbol, start_date, end_date, sector FROM index_membership ORDER BY symbol", conn
            )

    def get_benchmark_decimal(self, *, holdout_guard: HoldoutGuard | None = None) -> dict[str, Decimal]:
        """Authoritative exact Decimal benchmark close series (F3)."""
        with self._connect() as conn:
            if holdout_guard is not None:
                cutoff = holdout_guard.in_sample_cutoff_iso()
                rows = conn.execute(
                    "SELECT date, close, close_txt FROM benchmark WHERE date < ? ORDER BY date",
                    (cutoff,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT date, close, close_txt FROM benchmark ORDER BY date"
                ).fetchall()
        out = {
            str(r["date"]): Decimal(str(r["close_txt"]).strip() or str(r["close"]))
            for r in rows
        }
        if holdout_guard is not None:
            holdout_guard.assert_in_sample_dates(list(out.keys()))
        return out

    def get_benchmark(self, *, holdout_guard: HoldoutGuard | None = None) -> pd.Series:
        dec_map = self.get_benchmark_decimal(holdout_guard=holdout_guard)
        if not dec_map:
            return pd.Series(dtype=float)
        return pd.Series(
            [float(v) for v in dec_map.values()],
            index=list(dec_map.keys()),
            name="NIFTY100_IDX",
        )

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

    def get_latest_prices_decimal(self) -> tuple[str, dict[str, Decimal]]:
        """Authoritative exact Decimal latest raw closes from close_txt (F3)."""
        with self._connect() as conn:
            row = conn.execute("SELECT MAX(date) AS max_d FROM prices").fetchone()
            if not row or not row["max_d"]:
                return "", {}
            max_d = str(row["max_d"])
            px_rows = conn.execute(
                "SELECT symbol, close, close_txt FROM prices WHERE date = ?", (max_d,)
            ).fetchall()
        return max_d, {
            str(r["symbol"]).upper(): Decimal(str(r["close_txt"]).strip() or str(r["close"]))
            for r in px_rows
        }

    def get_latest_prices(self) -> tuple[str, dict[str, float]]:
        max_d, dec_px = self.get_latest_prices_decimal()
        return max_d, {sym: float(val) for sym, val in dec_px.items()}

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

    def survivorship_report(self) -> SurvivorshipReport | None:
        mem = self.get_membership_df()
        if mem.empty:
            return None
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
        return compute_survivorship_report(intervals, avail, days)

    def survivorship_warning(self) -> str:
        rep = self.survivorship_report()
        if rep is None:
            return "SURVIVORSHIP-BIAS WARNING: no point-in-time index membership intervals loaded."
        return rep.warning

    def summary(self) -> dict[str, Any]:
        close = self.get_close_matrix()
        latest_date, latest_prices = self.get_latest_prices()
        prov = self.get_provenance()
        ca_meta = self.get_corporate_actions_meta()
        mem_meta = self.get_membership_meta()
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
                "close_methodology_notes": list(prov.close_methodology_notes),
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
            "membership_hash": str(mem_meta["file_hash"]) if mem_meta else "",
            "corporate_actions_hash": str(ca_meta["file_hash"]) if ca_meta else "",
            "source_name": prov_meta["source_name"],
            "is_official": prov_meta["is_official"],
            "is_synthetic": prov_meta["is_synthetic"],
            "close_methodology_notes": list(prov.close_methodology_notes) if prov else [],
            "metadata": json.dumps(prov_meta),
            "survivorship_warning": self.survivorship_warning() if not close.empty else "",
            "limitations": list(HONEST_BACKTEST_LIMITATIONS),
        }
