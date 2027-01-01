"""D1 reproduction and Hypothesis property tests verifying veto semantics and exact Decimal equality."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from tests.fixtures.synthetic_market_data import generate_sample_market_data
from trading_firm.adapters.clock import FixedClock
from trading_firm.config import load_config
from trading_firm.domain.veto import EMPTY_VETO_PROVIDER, PointInTimeVetoProvider, VetoEvent
from trading_firm.strategy.backtester import run_backtest_suite
from trading_firm.strategy.momentum import compute_momentum_target_weights

PROJECT_ROOT = Path(__file__).resolve().parents[2]


_FIXTURE_CFG = load_config(PROJECT_ROOT)
_FIXTURE_PRICES, _FIXTURE_MEMBERSHIP, _FIXTURE_BENCH, _FIXTURE_ANN = generate_sample_market_data(
    seed=42, n_days=900
)
_FIXTURE_CLOSE = _FIXTURE_PRICES.pivot(index="date", columns="symbol", values="close").sort_index()
_FIXTURE_VETO_EVENTS = tuple(
    VetoEvent(
        symbol=str(a["symbol"]),
        published_at=date.fromisoformat(str(a["date"])),
        reason=str(a.get("event_type", "adverse_sentiment_veto")),
    )
    for a in _FIXTURE_ANN
    if a.get("veto")
)
_FIXTURE_VETOS = {ev.symbol for ev in _FIXTURE_VETO_EVENTS}


def _load_fixture_data():
    return _FIXTURE_CLOSE, _FIXTURE_MEMBERSHIP, _FIXTURE_BENCH, _FIXTURE_VETO_EVENTS


def test_d1_zero_vetoes_produce_identical_runs_and_accurate_counts() -> None:
    cfg = _FIXTURE_CFG
    schedules = cfg.to_domain_cost_schedules()
    close_df, membership_df, benchmark, _ = _load_fixture_data()
    clk = FixedClock(datetime(2026, 6, 15, 5, 0, tzinfo=UTC))

    rep_empty = run_backtest_suite(
        close_df,
        membership_df,
        benchmark,
        cfg.strategy,
        cfg.costs,
        cost_schedules=schedules,
        holdout_start=date(2025, 9, 23),
        veto_provider=EMPTY_VETO_PROVIDER,
        clock=clk,
    )
    assert rep_empty.no_veto_comparison is not None
    assert rep_empty.full_period.total_return_pct == rep_empty.no_veto_comparison.total_return_pct
    assert rep_empty.full_period.total_costs_inr == rep_empty.no_veto_comparison.total_costs_inr
    assert rep_empty.full_period.total_trades == rep_empty.no_veto_comparison.total_trades
    assert rep_empty.checksum == rep_empty.no_veto_checksum
    assert rep_empty.vetoed_trades == []
    assert rep_empty.full_period.vetoed_signals == 0
    assert rep_empty.in_sample.vetoed_signals == 0
    assert rep_empty.unseen_holdout.vetoed_signals == 0


def test_d1_segment_veto_counts_and_trade_ledger_match_source_of_truth() -> None:
    cfg = _FIXTURE_CFG
    schedules = cfg.to_domain_cost_schedules()
    close_df, membership_df, benchmark, veto_events = _load_fixture_data()
    clk = FixedClock(datetime(2026, 6, 15, 5, 0, tzinfo=UTC))
    provider = PointInTimeVetoProvider(
        veto_events,
        lag_days=cfg.strategy.veto_lag_days,
        expiry_days=cfg.strategy.veto_expiry_days,
    )

    rep = run_backtest_suite(
        close_df,
        membership_df,
        benchmark,
        cfg.strategy,
        cfg.costs,
        cost_schedules=schedules,
        holdout_start=date(2025, 9, 23),
        veto_provider=provider,
        clock=clk,
    )
    assert rep.no_veto_comparison is not None
    assert rep.full_period.vetoed_signals == len(rep.vetoed_trades)
    assert (
        rep.in_sample.vetoed_signals + rep.unseen_holdout.vetoed_signals
        == rep.full_period.vetoed_signals
    )
    assert all(t["symbol"] in _FIXTURE_VETOS for t in rep.vetoed_trades)
    if rep.full_period.vetoed_signals > 0:
        assert len(rep.vetoed_symbols) >= 1


@given(
    veto_mask=st.lists(st.booleans(), min_size=12, max_size=12),
)
@settings(max_examples=40, deadline=None)
def test_property_veto_only_removes_never_substitutes_or_upsizes(veto_mask: list[bool]) -> None:
    cfg = _FIXTURE_CFG
    close_df, membership_df, _, _ = _load_fixture_data()
    as_of = str(close_df.index[-1])
    as_of_d = date.fromisoformat(as_of)
    base_weights, base_vetoed = compute_momentum_target_weights(
        close_df, membership_df, as_of, 0.12, cfg.strategy, veto_provider=EMPTY_VETO_PROVIDER
    )
    assert base_vetoed == []
    base_syms = sorted(base_weights.keys())
    veto_set = {sym for sym, flag in zip(base_syms, veto_mask, strict=False) if flag}
    # Publish active vetoes dated as_of with lag=0 so they are live on as_of.
    provider = PointInTimeVetoProvider(
        [VetoEvent(symbol=sym, published_at=as_of_d) for sym in veto_set],
        lag_days=0,
        expiry_days=5,
    )

    vetoed_weights, vetoed_hit = compute_momentum_target_weights(
        close_df, membership_df, as_of, 0.12, cfg.strategy, veto_provider=provider
    )
    # 1. Veto NEVER adds any symbol not in the unvetoed top-N basket (no #13 substitution!)
    assert set(vetoed_weights.keys()).issubset(set(base_weights.keys()))
    # 2. Veto NEVER increases any remaining symbol's target weight
    for sym, w in vetoed_weights.items():
        assert Decimal(str(w)) <= Decimal(str(base_weights[sym]))
    # 3. No vetoed symbol remains in target weights
    assert set(vetoed_weights.keys()).isdisjoint(veto_set)
    # 4. Exact veto count matches removed symbols
    assert set(vetoed_hit) == (set(base_weights.keys()) & veto_set)
    # 5. Empty veto set yields identical weights
    if not veto_set:
        assert vetoed_weights == base_weights
