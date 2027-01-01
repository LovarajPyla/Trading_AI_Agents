"""Slice 5 tests: Real data provenance & synthetic refusal (B3), NSE bhavcopy, corporate actions,
survivorship warnings, data quality gates, immutable snapshots, and multi-market MarketProfile."""

from __future__ import annotations

import io
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from tests.fixtures.synthetic_market_data import seed_fixture_store
from trading_firm.adapters.calendar_yaml import load_market_calendar
from trading_firm.adapters.clock import FixedClock
from trading_firm.adapters.market_profile_yaml import YamlMarketProfileRepository, load_market_profile
from trading_firm.adapters.nse_bhavcopy import (
    NseBhavcopyAdapter,
    YahooFinanceUnofficialAdapter,
    parse_udiff_bhavcopy_csv,
    parse_yahoo_chart_json,
)
from trading_firm.adapters.snapshot_store import ImmutableSnapshotStore
from trading_firm.agents.firm import TradingFirm
from trading_firm.config import load_config
from trading_firm.data.store import MarketDataStore
from trading_firm.domain.market_data import (
    ConstituentInterval,
    CorporateAction,
    CorporateActionType,
    CrossValidationMismatchError,
    DataProvenance,
    OhlcvBar,
    SyntheticDataRefusedError,
    apply_corporate_actions,
    compute_survivorship_report,
    cross_validate_price_sources,
    ensure_non_synthetic,
    run_data_quality_gates,
)
from trading_firm.domain.market_profile import (
    MarketProfile,
    PriceBandRule,
    validate_market_profile,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 6, 12, 10, 15, tzinfo=UTC)

SAMPLE_UDIFF_CSV = (
    "TradDt,SctySrs,TckrSymb,OpnPric,HghPric,LwPric,ClsPric,TtlTradgVol\n"
    "2026-06-11,EQ,RELIANCE,2900.00,2950.00,2890.00,2930.50,4200000\n"
    "2026-06-11,BE,SKIPME,100.00,101.00,99.00,100.50,1000\n"
    "2026-06-11,EQ,TCS,4000.00,4040.00,3980.00,4010.25,1800000\n"
)


def _zip_bytes(filename: str, content: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, content)
    return buf.getvalue()


def test_b3_production_firm_refuses_synthetic_and_empty_datasets(tmp_path: Path) -> None:
    cfg = load_config(PROJECT_ROOT)
    cfg.firm.db_path = str(tmp_path / "empty.db")
    cfg.firm.kill_switch_file = str(tmp_path / "ks.state")
    cfg.firm.audit_anchor_file = str(tmp_path / "anc.jsonl")
    cfg.firm.allow_dev_self_sign = True

    empty_firm = TradingFirm(cfg, clock=FixedClock(T0))
    with pytest.raises(RuntimeError, match="No market data loaded"):
        empty_firm.run_backtest()
    empty_cycle = empty_firm.run_cycle()
    assert empty_cycle.status == "BLOCKED_NO_MARKET_DATA"
    assert empty_cycle.proposed_approvals == []

    # Now seed synthetic data explicitly marked is_synthetic=True
    seed_fixture_store(cfg.firm.db_path, is_synthetic=True)
    with pytest.raises(SyntheticDataRefusedError, match="synthetic"):
        empty_firm.run_backtest()
    syn_cycle = empty_firm.run_cycle()
    assert syn_cycle.status == "BLOCKED_SYNTHETIC_DATA"
    assert syn_cycle.proposed_approvals == []
    assert empty_firm.data_store.summary()["is_synthetic"] is True

    # Missing provenance fails closed too
    with pytest.raises(SyntheticDataRefusedError, match="no provenance"):
        ensure_non_synthetic(None, context="unit_test")


def test_nse_udiff_bhavcopy_adapter_parses_caches_and_attaches_provenance(tmp_path: Path) -> None:
    bars = parse_udiff_bhavcopy_csv(SAMPLE_UDIFF_CSV)
    assert [b.symbol for b in bars] == ["RELIANCE", "TCS"]
    assert bars[0].close == Decimal("2930.50")

    payload = _zip_bytes("BhavCopy_NSE_CM_20260611.csv", SAMPLE_UDIFF_CSV)
    calls: list[str] = []

    def fake_get(url: str, headers: dict[str, str], timeout: float) -> httpx.Response:
        assert "AgenticTradingFirm" in headers["User-Agent"]
        calls.append(url)
        return httpx.Response(200, content=payload)

    clk = FixedClock(T0)
    adapter = NseBhavcopyAdapter(
        cache_dir=tmp_path / "cache",
        clock=clk,
        min_interval_seconds=0.0,
        http_get_fn=fake_get,
    )
    fetched, prov = adapter.fetch_eod_bars(
        start_date=date(2026, 6, 11), end_date=date(2026, 6, 11)
    )
    assert len(fetched) == 2
    assert len(calls) == 1
    assert prov.is_official is True and prov.is_synthetic is False
    assert prov.source_name == "nse_udiff_bhavcopy"
    assert len(prov.content_hash) == 64

    # Second fetch hits local raw ZIP cache (0 additional HTTP calls)
    fetched2, _ = adapter.fetch_eod_bars(
        start_date=date(2026, 6, 11), end_date=date(2026, 6, 11)
    )
    assert fetched2 == fetched
    assert len(calls) == 1


def test_yahoo_unofficial_crosscheck_flags_unofficial_and_compares_tolerance() -> None:
    payload = {
        "chart": {
            "result": [
                {
                    "timestamp": [int(datetime(2026, 6, 11, 10, 0, tzinfo=UTC).timestamp())],
                    "indicators": {
                        "quote": [
                            {
                                "open": [2900.0],
                                "high": [2950.0],
                                "low": [2890.0],
                                "close": [2931.0],
                                "volume": [4199000],
                            }
                        ]
                    },
                }
            ]
        }
    }
    parsed = parse_yahoo_chart_json("RELIANCE", payload)
    assert len(parsed) == 1 and parsed[0].close == Decimal("2931.0")

    def fake_get(url: str, headers: dict[str, str], timeout: float) -> httpx.Response:
        return httpx.Response(200, json=payload)

    adapter = YahooFinanceUnofficialAdapter(clock=FixedClock(T0), http_get_fn=fake_get)
    sec_bars, sec_prov = adapter.fetch_eod_bars(
        start_date=date(2026, 6, 11), end_date=date(2026, 6, 11), symbols=["RELIANCE"]
    )
    assert sec_prov.is_official is False and sec_prov.is_synthetic is False
    assert "UNOFFICIAL" in sec_prov.license_note

    primary = parse_udiff_bhavcopy_csv(SAMPLE_UDIFF_CSV)
    ok_cv = cross_validate_price_sources(primary, sec_bars, tolerance_pct=Decimal("0.5"))
    assert ok_cv.passed is True and ok_cv.compared_rows == 1

    # Divergence above tolerance MUST raise CrossValidationMismatchError
    bad_sec = [
        OhlcvBar(
            trade_date=date(2026, 6, 11),
            symbol="RELIANCE",
            open=Decimal("2900"),
            high=Decimal("2950"),
            low=Decimal("2890"),
            close=Decimal("3100"),
            volume=100,
        )
    ]
    with pytest.raises(CrossValidationMismatchError, match="tolerance"):
        cross_validate_price_sources(primary, bad_sec, tolerance_pct=Decimal("0.5"))


def test_corporate_actions_split_bonus_dividend_and_symbol_change() -> None:
    raw = [
        OhlcvBar(date(2024, 10, 25), "OLDCO", Decimal("2000"), Decimal("2020"), Decimal("1980"), Decimal("2000"), 1000),
        OhlcvBar(date(2024, 10, 28), "OLDCO", Decimal("1000"), Decimal("1020"), Decimal("990"), Decimal("1010"), 2000),
    ]
    actions = [
        CorporateAction(
            symbol="OLDCO",
            ex_date=date(2024, 10, 28),
            action_type=CorporateActionType.BONUS,
            ratio_num=Decimal("2"),
            ratio_den=Decimal("1"),
            note="1:1 bonus issue",
        ),
        CorporateAction(
            symbol="OLDCO",
            ex_date=date(2024, 10, 28),
            action_type=CorporateActionType.SYMBOL_CHANGE,
            new_symbol="NEWCO",
        ),
    ]
    adj = apply_corporate_actions(raw, actions)
    assert all(b.symbol == "NEWCO" for b in adj)
    # Pre-bonus bar halved in price, doubled in volume; ex-date bar untouched
    assert adj[0].close == Decimal("1000.0000")
    assert adj[0].volume == 2000
    assert adj[1].close == Decimal("1010.0000")
    # Raw input untouched
    assert raw[0].close == Decimal("2000") and raw[0].symbol == "OLDCO"


def test_data_quality_survivorship_and_immutable_snapshot_roundtrip(tmp_path: Path) -> None:
    cal = load_market_calendar(PROJECT_ROOT / "config" / "calendars" / "nse_eq.yaml")
    bars = [
        OhlcvBar(date(2026, 6, 10), "RELIANCE", Decimal("100"), Decimal("102"), Decimal("99"), Decimal("100"), 1000),
        OhlcvBar(date(2026, 6, 12), "RELIANCE", Decimal("135"), Decimal("140"), Decimal("134"), Decimal("138"), 0),
    ]
    qr = run_data_quality_gates(bars, cal, outlier_return_threshold_pct=Decimal("25.0"))
    assert qr.passed is True  # No dupes or non-positive prices
    assert qr.missing_calendar_days == 1  # 2026-06-11 missing
    assert qr.outlier_return_rows == 1  # +38% flagged, NOT deleted
    assert qr.volume_anomalies == 1
    assert len(qr.limitations) >= 3

    surv = compute_survivorship_report(
        [ConstituentInterval("RELIANCE", date(2026, 6, 10), date(2026, 6, 12)),
         ConstituentInterval("DELISTEDX", date(2026, 6, 10), date(2026, 6, 12))],
        [("RELIANCE", date(2026, 6, 10)), ("RELIANCE", date(2026, 6, 12))],
        [date(2026, 6, 10), date(2026, 6, 11), date(2026, 6, 12)],
    )
    assert surv.missing_constituent_days == 4
    assert surv.missing_symbols == ("DELISTEDX", "RELIANCE")
    assert "SURVIVORSHIP-BIAS WARNING" in surv.warning

    prov = DataProvenance(
        source_name="nse_udiff_bhavcopy",
        source_url="https://nsearchives.nseindia.com/content/cm/",
        retrieved_at=T0,
        adjustment_method="raw_unadjusted_eod",
        license_note="test",
        content_hash=qr.dataset_hash,
        is_official=True,
        is_synthetic=False,
    )
    snap_store = ImmutableSnapshotStore(tmp_path / "snaps")
    h, p = snap_store.save_snapshot(bars, prov, qr, surv)
    assert (p.stat().st_mode & 0o777) == 0o600
    loaded = snap_store.load_snapshot(h)
    assert loaded["content_hash"] == h
    assert loaded["provenance"]["is_official"] is True

    # Load into MarketDataStore and verify truthful summary
    ms = MarketDataStore(tmp_path / "real.db")
    ms.load_ohlcv_bars(bars, prov, membership_intervals=[ConstituentInterval("RELIANCE", date(2026, 6, 10), date(2026, 6, 12))])
    assert ms.summary()["source_name"] == "nse_udiff_bhavcopy"
    assert ms.summary()["is_synthetic"] is False


def test_multi_market_profiles_nse_and_nyse_pass_same_contract() -> None:
    repo = YamlMarketProfileRepository(PROJECT_ROOT / "config" / "markets")
    nse = repo.get_profile("NSE_EQ")
    nyse = repo.get_profile("NYSE_EQ")

    for profile in (nse, nyse):
        assert validate_market_profile(profile) == profile
        cal = load_market_calendar(PROJECT_ROOT / profile.calendar_file)
        assert cal.market_id == profile.market_id
        assert cal.timezone_name == profile.timezone

    assert nse.currency == "INR" and nse.country == "IN" and nse.tick_size == Decimal("0.05")
    assert nyse.currency == "USD" and nyse.country == "US" and nyse.tick_size == Decimal("0.01")
    assert load_market_profile(PROJECT_ROOT / "config" / "markets" / "nyse_eq.yaml").market_id == "NYSE_EQ"

    # Invalid profile fails closed
    bad = MarketProfile(
        market_id="",
        country="IN",
        currency="INR",
        timezone="Asia/Kolkata",
        calendar_file="x.yaml",
        session_open_local="09:15",
        session_close_local="15:30",
        tick_size=Decimal("0.05"),
        lot_size=1,
        settlement_cycle="T+1",
        allow_short_selling=False,
        allow_derivatives=False,
        price_band_rule=PriceBandRule("daily_pct", Decimal("20"), "test"),
        benchmark_index_id="IDX",
        constituent_source="src",
        data_providers=("p1",),
        broker_bindings=("b1",),
        max_orders_per_second=5,
        regulatory_notes="",
    )
    with pytest.raises(ValueError, match="market_id"):
        validate_market_profile(bad)
