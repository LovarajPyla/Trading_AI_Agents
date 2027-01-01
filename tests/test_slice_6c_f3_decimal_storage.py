"""Slice 6c TDD regression tests for F3 (exact Decimal storage & ImmutableSnapshotStore ISIN fix)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from trading_firm.adapters.snapshot_store import ImmutableSnapshotStore
from trading_firm.data.store import MarketDataStore
from trading_firm.domain.market_data import (
    DataProvenance,
    OhlcvBar,
    compute_bars_hash,
    run_data_quality_gates,
)

T0 = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)


def test_f3_exact_decimal_roundtrip_more_than_four_places(tmp_path: Path) -> None:
    store = MarketDataStore(tmp_path / "dec.db")
    p_open = Decimal("1234.1234567890123456")
    p_high = Decimal("1240.9876543210987654")
    p_low = Decimal("1230.1111222233334444")
    p_close = Decimal("1237.5555666677778888")
    bar = OhlcvBar(date(2026, 5, 4), "PRECCO", p_open, p_high, p_low, p_close, 12345, "INEPREC0001")
    bench_val = Decimal("24567.123456789")
    bench = pd.Series([str(bench_val)], index=["2026-05-04"])
    store.load_ohlcv_bars(
        [bar],
        DataProvenance("nse_udiff_bhavcopy", "https://x", T0, "raw_unadjusted_eod", "lic", compute_bars_hash([bar]), True, False),
        benchmark=bench,
    )

    raw_bars = store.get_raw_ohlcv_bars()
    assert raw_bars[0].open == p_open
    assert raw_bars[0].high == p_high
    assert raw_bars[0].low == p_low
    assert raw_bars[0].close == p_close
    assert raw_bars[0].isin == "INEPREC0001"

    latest_date, latest_dec = store.get_latest_prices_decimal()
    assert latest_date == "2026-05-04"
    assert isinstance(latest_dec["PRECCO"], Decimal)
    assert latest_dec["PRECCO"] == p_close

    bench_dec = store.get_benchmark_decimal()
    assert bench_dec["2026-05-04"] == bench_val


def test_f3_load_dataframes_populates_decimal_text_and_legacy_backfill_is_safe(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    # Simulate a pre-Slice-6b database with REAL-only prices & benchmark tables
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "CREATE TABLE prices (date TEXT NOT NULL, symbol TEXT NOT NULL, open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL, volume INTEGER NOT NULL, PRIMARY KEY (date, symbol))"
        )
        conn.execute(
            "INSERT INTO prices VALUES ('2026-05-04', 'LEGCO', 100.25, 102.5, 99.75, 101.125, 500)"
        )
        conn.execute("CREATE TABLE benchmark (date TEXT PRIMARY KEY, close REAL NOT NULL)")
        conn.execute("INSERT INTO benchmark VALUES ('2026-05-04', 20000.5)")

    store = MarketDataStore(db_path)
    # Safe additive migration populated *_txt columns from legacy REAL without losing data
    raw_bars = store.get_raw_ohlcv_bars()
    assert raw_bars[0].close == Decimal("101.125")
    assert store.get_benchmark_decimal()["2026-05-04"] == Decimal("20000.5")

    # Overwrite with exact >4dp text via load_ohlcv_bars and verify backfill never clobbers it!
    hi = Decimal("101.125000999")
    exact_bar = OhlcvBar(date(2026, 5, 4), "LEGCO", hi, hi, hi, hi, 500, "INELEG0001")
    store.load_ohlcv_bars(
        [exact_bar],
        DataProvenance("nse_udiff_bhavcopy", "https://x", T0, "raw_unadjusted_eod", "lic", compute_bars_hash([exact_bar]), True, False),
    )
    store.backfill_decimal_text_columns()
    assert store.get_raw_ohlcv_bars()[0].close == hi

    # load_dataframes MUST also populate *_txt and benchmark.close_txt
    df_px = pd.DataFrame([
        {"date": "2026-05-05", "symbol": "DFCO", "open": "200.123456", "high": "205.0", "low": "199.0", "close": "202.987654", "volume": 100}
    ])
    df_mem = pd.DataFrame([
        {"symbol": "DFCO", "start_date": "2026-05-05", "end_date": "2026-05-05", "sector": "IT"}
    ])
    ser_b = pd.Series(["21000.123456"], index=["2026-05-05"])
    store.load_dataframes(df_px, df_mem, ser_b)
    _, dec_px = store.get_latest_prices_decimal()
    assert dec_px["DFCO"] == Decimal("202.987654")
    assert store.get_benchmark_decimal()["2026-05-05"] == Decimal("21000.123456")


def test_f3_bonus_immutable_snapshot_store_preserves_isin_and_detects_tamper(tmp_path: Path) -> None:
    snap_store = ImmutableSnapshotStore(tmp_path / "snaps")
    bars = [
        OhlcvBar(date(2026, 5, 4), "TCS", Decimal("3500.12345"), Decimal("3520.0"), Decimal("3490.0"), Decimal("3510.54321"), 10000, "INE467B01029")
    ]
    prov = DataProvenance("nse_udiff_bhavcopy", "https://x", T0, "raw_unadjusted_eod", "lic", compute_bars_hash(bars), True, False)
    digest, path = snap_store.save_snapshot(bars, prov, run_data_quality_gates(bars))

    loaded = snap_store.load_snapshot(digest)
    assert loaded["bars"][0]["isin"] == "INE467B01029"
    assert loaded["bars"][0]["close"] == "3510.54321"

    # Tampering with ISIN MUST fail integrity verification
    tampered = json.loads(path.read_text(encoding="utf-8"))
    tampered["bars"][0]["isin"] = "INE000TAMPER"
    path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ValueError, match="integrity mismatch"):
        snap_store.load_snapshot(digest)

    # Legacy snapshot JSON without 'isin' key whose hash was computed with isin="" still loads cleanly
    legacy_bar = OhlcvBar(date(2026, 5, 4), "TCS", Decimal("3500"), Decimal("3520"), Decimal("3490"), Decimal("3510"), 10000, "")
    legacy_hash = compute_bars_hash([legacy_bar])
    legacy_path = (tmp_path / "snaps") / f"{legacy_hash}.json"
    legacy_path.write_text(
        json.dumps(
            {
                "content_hash": legacy_hash,
                "bars": [
                    {
                        "trade_date": "2026-05-04",
                        "symbol": "TCS",
                        "open": "3500",
                        "high": "3520",
                        "low": "3490",
                        "close": "3510",
                        "volume": 10000,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert snap_store.load_snapshot(legacy_hash)["content_hash"] == legacy_hash
