"""Slice 6c TDD regression tests for F4 (OPERATOR_ASSERTION vs independently verifiable PROVIDER_RECEIPT)."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pandas as pd
import pytest

from trading_firm.adapters.clock import FixedClock
from trading_firm.adapters.nse_corporate_actions import (
    NseCorporateActionsAdapter,
    build_coverage_from_manifest,
    load_coverage_manifest,
    verify_provider_receipt_bundle,
)
from trading_firm.agents.firm import TradingFirm
from trading_firm.bootstrap import LiveModeGuardError, enforce_mode_safety
from trading_firm.config import load_config
from trading_firm.domain.corporate_actions import (
    ActionCoverageRecord,
    CorporateActionCoverageError,
    CoverageEvidenceKind,
    RawBar,
    adjust_prices_strict,
    compute_actions_inputs_hash,
    compute_raw_inputs_hash,
)
from trading_firm.domain.market_data import DataProvenance, OhlcvBar, compute_bars_hash
from trading_firm.domain.membership import VerifiedConstituentInterval

PROJECT_ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)


def test_f4_operator_manifest_is_assertion_only_and_cannot_impersonate_provider(tmp_path: Path) -> None:
    # Self-authored manifest attempting to claim official provider API source MUST be rejected
    spoof = tmp_path / "spoof.json"
    spoof.write_text(
        json.dumps(
            {
                "source": "nse_corporate_actions_api",
                "retrieved_at": T0.isoformat(),
                "symbols": ["TCS"],
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
                "source_hash": "unverified",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="OPERATOR_ASSERTION|cannot claim provider"):
        load_coverage_manifest(spoof)

    # Honest operator-supplied manifest succeeds ONLY as OPERATOR_ASSERTION with empty receipt_hash
    op_man = tmp_path / "op.json"
    op_man.write_text(
        json.dumps(
            {
                "source": "operator_csv:manual_review",
                "retrieved_at": T0.isoformat(),
                "symbols": ["TCS"],
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
                "source_hash": "sha256_operator_notes",
            }
        ),
        encoding="utf-8",
    )
    man = load_coverage_manifest(op_man)
    covs = build_coverage_from_manifest(man, [], csv_hash="csvh")
    assert covs[0].evidence_kind == CoverageEvidenceKind.OPERATOR_ASSERTION
    assert covs[0].receipt_hash == ""


def test_f4_provider_receipt_verification_binds_request_params_and_response_bytes(tmp_path: Path) -> None:
    raw_resp = json.dumps([]).encode("utf-8")
    resp_hash = hashlib.sha256(raw_resp).hexdigest()

    # Live adapter produces PROVIDER_RECEIPT coverage with bound receipt_hash
    ad = NseCorporateActionsAdapter(
        clock=FixedClock(T0),
        min_interval_seconds=0.0,
        http_get_fn=lambda u, h, t: httpx.Response(200, content=raw_resp),
    )
    _, covs, _ = ad.fetch_for_symbols(symbols=["TCS"], start_date=date(2026, 1, 1), end_date=date(2026, 12, 31))
    assert covs[0].evidence_kind == CoverageEvidenceKind.PROVIDER_RECEIPT
    assert len(covs[0].receipt_hash) == 64

    # Offline verifiable receipt bundle round-trip
    resp_file = tmp_path / "tcs_resp.json"
    resp_file.write_bytes(raw_resp)
    receipt_file = tmp_path / "tcs_receipt.json"
    receipt_payload = {
        "provider": "nse_corporate_actions_api",
        "request_url": "https://www.nseindia.in/api/corporates-corporateActions?index=equities&symbol=TCS&from_date=01-01-2026&to_date=31-12-2026",
        "request_params": {
            "index": "equities",
            "symbol": "TCS",
            "from_date": "01-01-2026",
            "to_date": "31-12-2026",
        },
        "http_status": 200,
        "retrieved_at": T0.isoformat(),
        "symbols": ["TCS"],
        "start_date": "2026-01-01",
        "end_date": "2026-12-31",
        "response_sha256": resp_hash,
    }
    receipt_file.write_text(json.dumps(receipt_payload), encoding="utf-8")
    cov = verify_provider_receipt_bundle(
        receipt_path=receipt_file,
        response_path=resp_file,
        clock=FixedClock(T0),
        expected_symbol="TCS",
        expected_start=date(2026, 1, 1),
        expected_end=date(2026, 12, 31),
    )
    assert cov.evidence_kind == CoverageEvidenceKind.PROVIDER_RECEIPT
    assert cov.receipt_hash == covs[0].receipt_hash

    # Reject tampered response bytes
    resp_file.write_bytes(b'[{"tampered": true}]')
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        verify_provider_receipt_bundle(
            receipt_path=receipt_file, response_path=resp_file, clock=FixedClock(T0),
            expected_symbol="TCS", expected_start=date(2026, 1, 1), expected_end=date(2026, 12, 31),
        )
    resp_file.write_bytes(raw_resp)

    # Reject mismatched params / status != 200 / future timestamp
    bad_sym = dict(receipt_payload, symbols=["INFY"])
    receipt_file.write_text(json.dumps(bad_sym), encoding="utf-8")
    with pytest.raises(ValueError, match="symbol"):
        verify_provider_receipt_bundle(
            receipt_path=receipt_file, response_path=resp_file, clock=FixedClock(T0),
            expected_symbol="TCS", expected_start=date(2026, 1, 1), expected_end=date(2026, 12, 31),
        )
    bad_status = dict(receipt_payload, http_status=503)
    receipt_file.write_text(json.dumps(bad_status), encoding="utf-8")
    with pytest.raises(ValueError, match="http_status"):
        verify_provider_receipt_bundle(
            receipt_path=receipt_file, response_path=resp_file, clock=FixedClock(T0),
            expected_symbol="TCS", expected_start=date(2026, 1, 1), expected_end=date(2026, 12, 31),
        )
    bad_future = dict(receipt_payload, retrieved_at=(T0 + timedelta(days=2)).isoformat())
    receipt_file.write_text(json.dumps(bad_future), encoding="utf-8")
    with pytest.raises(ValueError, match="future"):
        verify_provider_receipt_bundle(
            receipt_path=receipt_file, response_path=resp_file, clock=FixedClock(T0),
            expected_symbol="TCS", expected_start=date(2026, 1, 1), expected_end=date(2026, 12, 31),
        )
    for bad_obj, msg in [
        ([], "JSON object"),
        (dict(receipt_payload, end_date="2026-06-30"), "date range"),
        (dict(receipt_payload, request_params="not-a-dict"), "request_params must be"),
        (dict(receipt_payload, request_params={"symbol": "TCS", "from_date": "01-01-2025", "to_date": "31-12-2026"}), "do not match"),
        (dict(receipt_payload, provider="", request_url=""), "provider and request_url"),
    ]:
        receipt_file.write_text(json.dumps(bad_obj), encoding="utf-8")
        with pytest.raises(ValueError, match=msg):
            verify_provider_receipt_bundle(
                receipt_path=receipt_file, response_path=resp_file, clock=FixedClock(T0),
                expected_symbol="TCS", expected_start=date(2026, 1, 1), expected_end=date(2026, 12, 31),
            )


def test_f4_require_provider_receipt_policy_paper_vs_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = load_config(PROJECT_ROOT)
    # Defaults to False in paper mode
    assert cfg.firm.mode == "paper"
    assert cfg.strategy.require_provider_receipt is False

    # Unconditionally required in live mode
    cfg_live = cfg.model_copy(deep=True)
    cfg_live.firm.mode = "live"
    cfg_live.firm.live_acknowledged = True
    cfg_live.firm.allow_dev_self_sign = False
    cfg_live.risk_limits.enforce_market_hours = True
    cfg_live.risk_limits.require_owner_approval = True
    cfg_live.strategy.require_provider_receipt = False
    monkeypatch.setenv("TRADING_FIRM_LIVE_CONFIRM", "I_ACCEPT_REAL_RISK")
    monkeypatch.setenv("TRADING_FIRM_OWNER_PUBLIC_KEY", "dummy_pub_key")
    with pytest.raises(LiveModeGuardError, match="require_provider_receipt"):
        enforce_mode_safety(cfg_live)
    monkeypatch.delenv("TRADING_FIRM_OWNER_PUBLIC_KEY", raising=False)

    # When require_provider_receipt=True, OPERATOR_ASSERTION coverage MUST be refused!
    cfg.firm.db_path = str(tmp_path / "f4.db")
    cfg.firm.kill_switch_file = str(tmp_path / "f4.ks")
    cfg.firm.audit_anchor_file = str(tmp_path / "f4.anc")
    cfg.firm.allow_dev_self_sign = True
    cfg.strategy.require_provider_receipt = True
    firm = TradingFirm(cfg, clock=FixedClock(T0))
    days = [date(2026, 5, 4), date(2026, 5, 5)]
    bars = [OhlcvBar(d, "TCS", Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), 1000, "INE467B") for d in days]
    raw_bars = [RawBar(b.trade_date, b.symbol, b.open, b.high, b.low, b.close, b.volume, b.isin) for b in bars]
    firm.data_store.load_ohlcv_bars(
        bars,
        DataProvenance("nse_udiff_bhavcopy", "https://nsearchives.nseindia.com/content/cm/", T0, "raw_unadjusted_eod", "official", compute_bars_hash(bars), True, False),
        benchmark=pd.Series([100.0, 101.0], index=[d.isoformat() for d in days]),
    )
    firm.data_store.save_verified_membership(
        [VerifiedConstituentInterval("TCS", days[0], days[-1], "IT", "INE467B", "pdf1", "owner")],
        file_hash="mh", source_name="csv", updated_at=T0,
    )
    adj_res = adjust_prices_strict(raw_bars, [], include_dividends=False, calendar=firm.calendar)
    firm.data_store.save_corporate_actions(
        [],
        [ActionCoverageRecord("TCS", days[0], days[-1], 0, "operator_csv:manual", T0, "h1", evidence_kind=CoverageEvidenceKind.OPERATOR_ASSERTION, receipt_hash="")],
        file_hash="h1", source_name="operator_csv:manual", adjustment_method=adj_res.adjustment_method, updated_at=T0,
    )
    firm.data_store.save_adjusted_bars(
        adj_res.adjusted_bars,
        raw_input_hash=compute_raw_inputs_hash(raw_bars),
        actions_input_hash=compute_actions_inputs_hash([]),
        adjustment_method=adj_res.adjustment_method,
        updated_at=T0,
    )
    with pytest.raises(CorporateActionCoverageError, match="PROVIDER_RECEIPT|OPERATOR_ASSERTION"):
        firm._enforce_slice6_data_gates(context="backtest")
