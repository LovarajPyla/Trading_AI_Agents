"""Verify backtester determinism, point-in-time membership, Indian costs, future-invariance, and AI veto."""

from __future__ import annotations

from trading_firm.agents.firm import TradingFirm
from trading_firm.strategy.momentum import active_members_on_date


def test_backtest_is_deterministic_future_invariant_and_cost_adjusted(firm: TradingFirm) -> None:
    r1 = firm.run_backtest()
    r2 = firm.run_backtest()

    assert r1.determinism_passed is True
    assert r1.future_invariance_passed is True
    assert r1.pit_membership_used is True
    assert r1.checksum == r2.checksum
    assert r1.full_period.total_costs_inr > 0
    assert r1.unseen_holdout.start_date != r1.in_sample.start_date
    assert r1.no_veto_comparison is not None
    # No target weight exceeds 10% cap
    assert all(w <= 0.100001 for w in r1.latest_target_weights.values())


def test_point_in_time_membership_excludes_future_and_dropped_stocks(firm: TradingFirm) -> None:
    mem = firm.data_store.get_membership_df()
    early_date = str(mem["start_date"].min())
    late_date = str(mem["end_date"].max())

    early_members = active_members_on_date(mem, early_date)
    late_members = active_members_on_date(mem, late_date)

    assert "OLDMEMBER1" in early_members
    assert "OLDMEMBER1" not in late_members
    assert "NEWENTRY1" not in early_members
    assert "NEWENTRY1" in late_members
