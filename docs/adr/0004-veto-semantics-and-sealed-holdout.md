# ADR-0004: Non-Substituting AI Veto, Sealed Single-Use Holdout, and Money Value Object

- **Status**: Accepted (Phase 1.5 — Slice A)
- **Date**: 2026-12-31

## Context
Live inspection surfaced two quantitative correctness defects:
1. **D1 (AI veto contradiction)**: The momentum loop skipped vetoed top-N stocks and continued selecting rank #N+1 (violating the block-only invariant), `latest_vetoed` overwrote earlier rebalances (showing `0 vetoed` alongside a different no-veto return), and segment veto counts were hardcoded/misattributed.
2. **D2 (Holdout leakage)**: `POST /api/backtest/run` allowed repeated unauthenticated re-runs over the unseen holdout window with no lineage sealing or contamination tracking.

## Decision
1. **Non-substituting veto**: Select top-N positive-momentum stocks first, size equally from N, then remove vetoed symbols (leaving cash). Always run both `veto_run` and `no_veto_run` on identical code paths with exact per-segment `vetoed_signals` and `vetoed_trades` ledger.
2. **Sealed single-use holdout**: Introduce fixed calendar `holdout_start`, `HoldoutGuard` (blocks reading `date >= holdout_start` on research/in-sample paths), and `SqliteHoldoutRegistry` (exact-once per `strategy_version_hash`, marks `BURNED_LINEAGE` if parameters change under the same lineage after a look, SHA-256 checksum verified on read, signed audit log entry).
3. **Exact Decimal & multi-market Money**: Introduce immutable `Money(Decimal, ISO-4217)` and `FxRatePort` in `domain/`/`ports/`; reuse `domain/costs.py` `CostSchedule` in the backtester with exact `Decimal` cash/cost accounting.
4. **Dashboard/API**: Replace unrestricted re-run button with `Re-run In-Sample Only` (`POST /api/backtest/in-sample`) and display single-source-of-truth veto counts and holdout seal status.
