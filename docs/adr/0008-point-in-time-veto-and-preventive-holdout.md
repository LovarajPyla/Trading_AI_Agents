# ADR-0008: Point-in-Time AI Veto and Preventive Sealed Holdout

- **Status**: Accepted (Slice 4)
- **Date**: 2027-01-01
- **Defects addressed**: B2 (look-ahead bias in AI veto), B7/F5 (preventive single-use holdout sealing & real code hashing)

## Context

1. **B2 — Undated AI veto set caused look-ahead bias**: `TradingFirm.run_backtest` collapsed all adverse announcements into an undated `set[str]`, and `compute_momentum_target_weights` excluded those symbols on every historical rebalance date. An adverse announcement published on `2026-06-12` therefore vetoed trades in 2023–2025, inflating backtest returns.
2. **F5 — Holdout was detective, not preventive**: `run_backtest` re-simulated the holdout window on every call and returned fresh holdout numbers even after parameters changed (`BURNED_LINEAGE` was only a label). `code_hash` was the literal `"slice_a_v1"`, and `MarketDataStore` read all rows unconditionally without a SQL date ceiling.

## Decision

1. **Pure-stdlib `PointInTimeVetoProvider` (`domain/veto.py`)**:
   - Define `VetoEvent(symbol, published_at, reason)` and the `VetoProvider` protocol (`active_vetoes_on(as_of: date) -> frozenset[str]`).
   - At rebalance date `d`, an event is active only when `published_at + lag_days <= d <= published_at + lag_days + expiry_days`. Defaults live in `StrategyConfig` (`veto_lag_days=1`, `veto_expiry_days=30`).
   - `compute_momentum_target_weights` and `run_backtest_suite` accept `veto_provider: VetoProvider | None` instead of `veto_symbols: set[str]`. `verify_future_invariance` now perturbs both future prices/benchmark **and** injects future `VetoEvent`s dated strictly after the cutoff date.
   - `research_dev` preserves dated `veto_events` and `backtest_dev` constructs `PointInTimeVetoProvider` from those events.
   - D1 invariant remains unchanged: vetoes leave the slot in cash and never substitute or upsize remaining holdings.

2. **Preventive Holdout Sealing & SQL-layer `HoldoutGuard`**:
   - Add `compute_code_hash_from_sources` in `domain/holdout.py` and compute `TradingFirm._strategy_code_hash()` from real source bytes of `strategy/momentum.py`, `strategy/regime.py`, `strategy/backtester.py`, and `domain/veto.py`.
   - Enforce `HoldoutGuard` directly inside `MarketDataStore.get_close_matrix`, `get_benchmark`, and `get_announcements` via `WHERE date < ?` plus defense-in-depth `assert_in_sample_dates`.
   - Before reading any holdout rows in `run_backtest(in_sample_only=False)`:
     - Hash the in-sample slice (`_in_sample_snapshot_hash(guard)`) and build `StrategyVersion`.
     - If the exact `strategy_version_hash` already exists in `SqliteHoldoutRegistry`, return the stored sealed `BacktestReport` (`holdout_reused_from_seal=True`) without reading or recomputing holdout rows.
     - If the same `(lineage_family_id, holdout_split_hash)` already evaluated a different version hash, log `holdout_refused_burned_lineage` and raise `HoldoutAlreadyUsedError` (mapped to HTTP `409 Conflict` on `POST /api/backtest/run`).
   - First-ever evaluation passes `audit_log=self.audit_log` to `SqliteHoldoutRegistry.record_evaluation`.
   - Display code hash prefix, PIT lag/expiry window, and sealed reuse date on the dashboard Backtest tab.

## Consequences

- Future announcements can no longer influence past rebalance signals or historical returns.
- Tuning parameters or changing strategy code after looking at a holdout split is physically blocked rather than merely labelled.
- Legitimate repeat reads of the exact same frozen strategy version return the sealed stored snapshot without recomputing holdout rows.
- `domain/veto.py` and `domain/holdout.py` remain pure stdlib and are added to the 100% branch coverage CI gate where feasible.
