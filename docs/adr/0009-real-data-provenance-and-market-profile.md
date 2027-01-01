# ADR-0009: Real Market Data Provenance, Synthetic Refusal, and Multi-Market `MarketProfile`

- **Status**: Accepted (Slice 5)
- **Date**: 2027-01-01
- **Defects addressed**: B3 (synthetic data in production decision path), Section 4.5 (multi-market readiness)

## Context

Previously `MarketDataStore.ensure_seeded()` silently populated SQLite with synthetic random prices (`seed=42`) on startup, and `TradingFirm` backtests and daily briefings cited `"Local SQLite Store (synthetic NSE seed 42)"` without refusing fake data or reporting survivorship gaps. In addition, market conventions were implicitly India-specific.

## Decision

1. **Zero synthetic data in production paths (B3)**:
   - Removed `src/trading_firm/data/sample_data.py` and `MarketDataStore.ensure_seeded()`. The offline fixture moved strictly to `tests/fixtures/synthetic_market_data.py`.
   - Added an AST ban in `tests/test_architecture.py` failing CI if anything under `src/` imports synthetic generators.
   - Added `DataProvenance` and fail-closed `ensure_non_synthetic()` in pure-stdlib `domain/market_data.py`. Both `TradingFirm.run_backtest()` and `TradingFirm.run_cycle()` refuse empty stores (`BLOCKED_NO_MARKET_DATA`) or synthetic provenance (`SyntheticDataRefusedError` / `BLOCKED_SYNTHETIC_DATA`).
   - Added a red `SYNTHETIC DATA` banner and provenance/survivorship/limitations panel to the web dashboard.

2. **Real NSE ingestion, quality, corporate actions, survivorship, and snapshots**:
   - `adapters/nse_bhavcopy.py`: `NseBhavcopyAdapter` for official NSE UDiFF CM EOD bhavcopy ZIP archives (`nsearchives.nseindia.com`), with descriptive `User-Agent`, polite throttling, retry backoff, local raw-ZIP caching, and `is_official=True` provenance; plus `YahooFinanceUnofficialAdapter` explicitly flagged `is_official=False` for secondary cross-checking.
   - `domain/market_data.py`: exact-`Decimal` `apply_corporate_actions()` (splits, bonuses, dividends, symbol changes), `compute_survivorship_report()`, `run_data_quality_gates()` (flags outliers rather than deleting them), `cross_validate_price_sources()`, and `HONEST_BACKTEST_LIMITATIONS`.
   - `adapters/snapshot_store.py`: write-once content-hashed JSON snapshots (`0700` dir, `0600` file, `fsync`) with integrity verification on load.
   - Added `trading-firm data status` and `trading-firm data import-bhavcopy` CLI commands.

3. **Multi-market `MarketProfile` (4.5)**:
   - Added pure-stdlib `domain/market_profile.py` + `ports/market_data.py` + `adapters/market_profile_yaml.py`.
   - Shipped complete `config/markets/nse_eq.yaml` (`INR`, `Asia/Kolkata`, `T+1`, tick `0.05`) and thin example `config/markets/nyse_eq.yaml` + `config/calendars/nyse_eq.yaml` (`USD`, `America/New_York`, `T+1`, tick `0.01`, LULD), both passing the same contract test without changing `domain/`.

## Consequences

- Starting a fresh production database will never fabricate fake returns or orders; operators must explicitly import real EOD data.
- Adding a new exchange or country requires only a market profile YAML, holiday calendar YAML, cost schedule, and external adapters — zero edits to `domain/`.
- Free public EOD sources may still have vendor revisions or missing delisted names; survivorship gaps and limitations are now printed on every report.
