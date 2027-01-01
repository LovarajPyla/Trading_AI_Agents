"""Slice 4 tests: Point-in-time AI veto (B2) and preventive sealed holdout (F5)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st

from tests.fixtures.synthetic_market_data import generate_sample_market_data
from trading_firm.adapters.clock import FixedClock
from trading_firm.agents.firm import TradingFirm
from trading_firm.config import load_config
from trading_firm.domain.holdout import (
    HoldoutAlreadyUsedError,
    HoldoutGuard,
    build_holdout_split,
    compute_code_hash_from_sources,
)
from trading_firm.domain.veto import (
    EMPTY_VETO_PROVIDER,
    PointInTimeVetoProvider,
    VetoEvent,
)
from trading_firm.strategy.backtester import _simulate, run_backtest_suite
from trading_firm.strategy.momentum import compute_momentum_target_weights
from trading_firm.web.app import create_app

PROJECT_ROOT = Path(__file__).resolve().parents[1]

_CFG = load_config(PROJECT_ROOT)
_PRICES, _MEMBERSHIP, _BENCH, _ANN = generate_sample_market_data(seed=42, n_days=900)
_CLOSE = _PRICES.pivot(index="date", columns="symbol", values="close").sort_index()
_ALL_SYMS = sorted(str(c) for c in _CLOSE.columns)


def test_pit_veto_provider_lag_expiry_and_validation() -> None:
    with pytest.raises(ValueError, match="lag_days"):
        PointInTimeVetoProvider((), lag_days=-1)
    with pytest.raises(ValueError, match="expiry_days"):
        PointInTimeVetoProvider((), expiry_days=-1)

    ev = VetoEvent(symbol="ADANIPORTS", published_at=date(2026, 6, 12), reason="probe")
    provider = PointInTimeVetoProvider((ev,), lag_days=1, expiry_days=30)

    assert provider.events == (ev,)
    assert provider.lag_days == 1
    assert provider.expiry_days == 30
    assert EMPTY_VETO_PROVIDER.active_vetoes_on(date(2026, 6, 13)) == frozenset()

    # Before lag completes -> NOT active (no same-day/earlier look-ahead!)
    assert provider.active_vetoes_on(date(2026, 6, 11)) == frozenset()
    assert provider.active_vetoes_on(date(2026, 6, 12)) == frozenset()

    # Effective window: [2026-06-13, 2026-07-13] inclusive
    assert provider.active_vetoes_on(date(2026, 6, 13)) == frozenset({"ADANIPORTS"})
    assert provider.active_vetoes_on(date(2026, 7, 13)) == frozenset({"ADANIPORTS"})

    # After expiry -> cleared
    assert provider.active_vetoes_on(date(2026, 7, 14)) == frozenset()


def test_b2_late_announcement_cannot_retroactively_veto_earlier_rebalances() -> None:
    """Reproduces B2: a 2026-06-12 veto must NOT alter any 2023-2025 rebalance or return."""
    schedules = _CFG.to_domain_cost_schedules()
    clk = FixedClock(datetime(2026, 6, 15, 5, 0, tzinfo=UTC))
    late_provider = PointInTimeVetoProvider(
        (VetoEvent(symbol="ADANIPORTS", published_at=date(2026, 6, 12), reason="late_adverse"),),
        lag_days=1,
        expiry_days=30,
    )
    rep = run_backtest_suite(
        _CLOSE,
        _MEMBERSHIP,
        _BENCH,
        _CFG.strategy,
        _CFG.costs,
        cost_schedules=schedules,
        holdout_start=date(2025, 9, 23),
        veto_provider=late_provider,
        clock=clk,
    )
    # 2026-06-12 is the final bar; with lag=1 the veto only activates 2026-06-13 onward.
    assert rep.vetoed_trades == []
    assert rep.full_period.vetoed_signals == 0
    assert rep.checksum == rep.no_veto_checksum
    assert rep.future_invariance_passed is True
    assert rep.veto_lag_days == _CFG.strategy.veto_lag_days
    assert rep.veto_expiry_days == _CFG.strategy.veto_expiry_days


@given(
    future_sym_indices=st.lists(
        st.integers(min_value=0, max_value=len(_ALL_SYMS) - 1), min_size=1, max_size=6
    ),
    offset_days=st.integers(min_value=1, max_value=60),
)
@settings(max_examples=20, deadline=None)
def test_property_appending_future_vetoes_never_changes_past_signals(
    future_sym_indices: list[int], offset_days: int
) -> None:
    as_of = str(_CLOSE.index[500])
    as_of_d = date.fromisoformat(as_of)
    from datetime import timedelta

    base_ev = VetoEvent(symbol=_ALL_SYMS[0], published_at=as_of_d - timedelta(days=5))
    base_provider = PointInTimeVetoProvider((base_ev,), lag_days=1, expiry_days=30)
    future_evs = tuple(
        VetoEvent(
            symbol=_ALL_SYMS[i],
            published_at=as_of_d + timedelta(days=offset_days),
            reason="future_event",
        )
        for i in future_sym_indices
    )
    extended_provider = PointInTimeVetoProvider(
        (base_ev, *future_evs), lag_days=1, expiry_days=30
    )

    w_base, v_base = compute_momentum_target_weights(
        _CLOSE.iloc[:501], _MEMBERSHIP, as_of, 0.12, _CFG.strategy, veto_provider=base_provider
    )
    w_ext, v_ext = compute_momentum_target_weights(
        _CLOSE.iloc[:501], _MEMBERSHIP, as_of, 0.12, _CFG.strategy, veto_provider=extended_provider
    )
    assert w_base == w_ext
    assert v_base == v_ext


def test_backtester_invariance_detects_no_lookahead_even_with_active_historical_veto() -> None:
    """Ensure active historical veto stays future-invariant and differs from empty provider."""
    mid_date = date.fromisoformat(str(_CLOSE.index[350]))
    sym = _ALL_SYMS[0]
    ev = VetoEvent(symbol=sym, published_at=mid_date, reason="mid_event")
    provider = PointInTimeVetoProvider((ev,), lag_days=1, expiry_days=90)

    sim_base = _simulate(
        _CLOSE,
        _MEMBERSHIP,
        _BENCH,
        _CFG.strategy,
        _CFG.costs,
        initial_capital_inr=_CFG.to_decimal_capital(),
        veto_provider=EMPTY_VETO_PROVIDER,
        holdout_start=date(2025, 9, 23),
    )
    sim_pit = _simulate(
        _CLOSE,
        _MEMBERSHIP,
        _BENCH,
        _CFG.strategy,
        _CFG.costs,
        initial_capital_inr=_CFG.to_decimal_capital(),
        veto_provider=provider,
        holdout_start=date(2025, 9, 23),
    )
    # Signals strictly on or before mid_date must be identical.
    for d, w in sim_base["signals_history"].items():
        if d <= mid_date.isoformat():
            assert sim_pit["signals_history"][d] == w


def test_code_hash_changes_on_source_edit_and_ignores_input_order() -> None:
    h1 = compute_code_hash_from_sources([("a.py", b"x = 1"), ("b.py", b"y = 2")])
    h2 = compute_code_hash_from_sources([("b.py", b"y = 2"), ("a.py", b"x = 1")])
    h3 = compute_code_hash_from_sources([("a.py", b"x = 2"), ("b.py", b"y = 2")])
    assert len(h1) == 64
    assert h1 == h2
    assert h1 != h3


def test_data_store_holdout_guard_blocks_holdout_rows_in_sql(firm: TradingFirm) -> None:
    cutoff = date(2025, 9, 23)
    split = build_holdout_split(cutoff)
    guard = HoldoutGuard(split)
    assert guard.split == split
    cutoff_iso = cutoff.isoformat()

    is_close = firm.data_store.get_close_matrix(holdout_guard=guard)
    is_bench = firm.data_store.get_benchmark(holdout_guard=guard)
    is_ann = firm.data_store.get_announcements(holdout_guard=guard)

    assert not is_close.empty
    assert all(str(d) < cutoff_iso for d in is_close.index)
    assert all(str(d) < cutoff_iso for d in is_bench.index)
    assert all(str(a["date"]) < cutoff_iso for a in is_ann)


def test_preventive_holdout_sealing_returns_stored_result_and_refuses_tuning(
    firm: TradingFirm,
) -> None:
    # 1. First evaluation seals holdout and uses real strategy code hash (not literal "slice_a_v1").
    r1 = firm.run_backtest(in_sample_only=False)
    assert len(r1.code_hash) == 64
    assert r1.code_hash != "slice_a_v1"
    assert len(r1.data_snapshot_hash) == 64
    assert r1.holdout_status == "SEALED_USED"
    assert r1.holdout_reused_from_seal is False

    events = [e.event_type for e in firm.audit_log.list_events(limit=200)]
    assert "holdout_evaluated_once" in events

    # 2. Mutate holdout rows directly in SQLite AFTER the first look.
    #    Repeat call for the exact same version must return the STORED sealed result
    #    without touching or recomputing holdout rows.
    cutoff_iso = firm.config.strategy.holdout_start.isoformat()
    with sqlite3.connect(str(firm.config.db_file)) as conn:
        conn.execute("UPDATE prices SET close = close * 9.0 WHERE date >= ?", (cutoff_iso,))
        conn.commit()

    r2 = firm.run_backtest(in_sample_only=False)
    assert r2.holdout_reused_from_seal is True
    assert r2.evaluated_at == r1.evaluated_at
    assert r2.unseen_holdout.total_return_pct == r1.unseen_holdout.total_return_pct
    assert r2.checksum == r1.checksum

    # 3. Tuning a parameter after looking at the holdout must be PREVENTIVELY REFUSED.
    firm.config.strategy.top_n_holdings = 10
    with pytest.raises(HoldoutAlreadyUsedError, match="already evaluated"):
        firm.run_backtest(in_sample_only=False)

    events_after = [e.event_type for e in firm.audit_log.list_events(limit=200)]
    assert "holdout_refused_burned_lineage" in events_after

    # 4. In-sample research remains allowed and strictly obeys HoldoutGuard.
    r_is = firm.run_backtest(in_sample_only=True)
    assert r_is.in_sample_only is True
    assert all(pt["date"] < cutoff_iso for pt in r_is.equity_curve)
    assert r_is.holdout_status == "SEALED_USED"


def test_run_cycle_uses_dated_veto_events(firm: TradingFirm) -> None:
    res = firm.run_cycle("Check dated veto events")
    assert res.research is not None
    assert "veto_events" in res.research.deliverable
    for ev in res.research.deliverable["veto_events"]:
        assert "symbol" in ev and "published_at" in ev
        date.fromisoformat(ev["published_at"])


def test_web_api_returns_409_when_tuned_strategy_hits_burned_holdout(
    firm: TradingFirm, tmp_path: Path
) -> None:
    import pyotp

    from trading_firm.adapters.web_auth import (
        Argon2PasswordHasher,
        PyOtpVerifier,
        SqliteSessionStore,
    )
    from trading_firm.domain.web_auth import AuthConfig, WebAuthService

    secret = pyotp.random_base32()
    pw = "StrongOwnerPass!2027"
    hasher = Argon2PasswordHasher()
    auth_service = WebAuthService(
        config=AuthConfig(
            owner_username="owner",
            password_hash=hasher.hash_password(pw),
            totp_secret=secret,
            session_ttl_seconds=900,
            step_up_window_seconds=120,
            max_failed_attempts=3,
            lockout_seconds=300,
            cookie_secure=False,
        ),
        password_hasher=hasher,
        totp_verifier=PyOtpVerifier(),
        session_store=SqliteSessionStore(db_path=tmp_path / "sessions_409.db"),
        clock=firm.control_plane.clock,
    )

    firm.run_backtest(in_sample_only=False)
    firm.config.strategy.top_n_holdings = 9  # tune after seeing holdout

    app = create_app(firm=firm, auth_service=auth_service)
    client = TestClient(app)
    code = pyotp.TOTP(secret).at(int(firm.control_plane.clock.now_utc().timestamp()))
    login_resp = client.post(
        "/api/auth/login",
        json={"username": "owner", "password": pw, "totp_code": code},
    )
    assert login_resp.status_code == 200
    csrf = login_resp.json()["csrf_token"]

    resp = client.post("/api/backtest/run", headers={"X-CSRF-Token": csrf})
    assert resp.status_code == 409
    assert "already evaluated" in resp.json()["detail"]
