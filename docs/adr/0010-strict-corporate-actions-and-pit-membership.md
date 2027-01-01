# ADR-0010: Strict Corporate Actions, ISIN Chaining, Fetch Coverage & Verified PIT Membership

- **Status**: Accepted (Slice 6)
- **Date**: 2027-01-01
- **Defects addressed**: P1 (unadjusted splits corrupt returns), P2 (empty universe silently disables filtering), plus 10 Slice 6 review amendments

## Decision

1. **Pure-stdlib `domain/corporate_actions.py`**:
   - Separate `RawBar` (sizing/fills) from `AdjustedBar` (signals/returns) using exact `Decimal` (`ROUND_HALF_UP`).
   - Chain both symbol and **ISIN** renames via `SecurityIdentityLink`.
   - Default treatment: `split_bonus_rights_adjusted_dividends_excluded` (price-return; compare to a price-return benchmark).
   - **Never guess factors**: rights without ratio/subscription price and demergers/mergers without explicit factors exclude the symbol and emit a review item.
   - **Cross-check** parsed split/bonus/rights factors against `ex-date open / previous close` (never `PrvsClsgPric`); block/exclude on mismatch beyond `ca_factor_tolerance_pct` (default `15.0%`).
   - **Fetch coverage proof** per `(symbol, start_date, end_date)` via `ActionCoverageRecord` (`row_count == 0` is valid only when covered; missing coverage raises `CorporateActionCoverageError`).
   - Record-date-only actions (`ex_date=None`) and unexplained adjusted jumps (`> 20%`) emit per-symbol lookup flags.
2. **Position-level CA processing**: `apply_action_to_position()` integrated into `DecimalPaperBroker` (`dec_paper_ca_events` audit table) and `LedgerReconciliationAdapter`.
3. **Pure-stdlib `domain/membership.py` & `momentum.py`**:
   - Removed the silent fallback (`if members and sym not in members:`); empty active membership now raises `MembershipCoverageError`.
   - Verified PIT membership CSV requires `source_pdf_hash` per interval; backtests start only where verified coverage exists and fail closed when survivorship missing-% exceeds `max_survivorship_missing_pct` (`2.0%`).
4. **Provenance & Terms**:
   - Verified and recorded **August 3, 2026** and **December 7, 2026** NSE **Closing Auction Session (CAS)** close-price methodology breaks in `DataProvenance.close_methodology_notes`.
   - Enforced `enforce_non_unofficial_primary()` so Yahoo Finance stays secondary-only.
   - Documented **NSE Website Terms of Use** prohibition on automated scraping without consent in `docs/DATA_SOURCES.md`; scheduled downloads remain disabled until licensed credentials are provided.
5. **Bandit hygiene**: replaced `assert updated is not None` (`B101`) in `control/approval_queue.py` with explicit `RuntimeError`.

## Slice 6b Amendments (PR #9 Review — Fixes R1–R4 / F1–F7)

1. **ISIN end-to-end & orphan-action check (R1 / F1)**:
   - Parsed `ISIN` from NSE UDiFF bhavcopy into `OhlcvBar.isin` and `prices.isin` (additive migration); bound `isin` into `compute_bars_hash()`.
   - Updated `adjust_prices_strict()` to build symbol→ISIN lookup maps so one-sided ISIN presence (e.g., action has `ISIN`, legacy bar lacks `ISIN`) still resolves to one canonical security identity instead of silently leaving prices raw.
   - Added orphan-action refusal: any dated non-`SYMBOL_CHANGE` action matching no bars or falling outside that security's bar range raises `CorporateActionDataError`.
2. **Evidence-based coverage manifests & enforced jump gate (R2 / F2)**:
   - Removed self-declared `--start/--end` coverage minting from `trading-firm data import-actions`; `--manifest <json>` (`source`, `retrieved_at`, `symbols`, `start_date`, `end_date`, `source_hash`) is now mandatory. An empty actions CSV cannot certify coverage by itself.
   - Added enforced `detect_unexplained_jumps()` gate inside `TradingFirm._enforce_slice6_data_gates()` over PIT index members' adjusted series; unresolved jumps refuse backtests/cycles unless covered by an Ed25519 owner-signed `JumpWaiver` (verified via `ApprovalVerifier.verify_payload()` and audited).
3. **Derived `adjusted_prices` view with input hashes (R3 / F3)**:
   - Added `adjusted_prices_meta` storing `raw_input_hash` and `actions_input_hash`.
   - `MarketDataStore.load_ohlcv_bars()` automatically recomputes `adjusted_prices` whenever actions are already loaded; `_enforce_slice6_data_gates()` rejects stale adjusted dates (`adj_last != raw_last`) or mismatched input hashes.
4. **Exact Decimal raw OHLCV read path (R4 / F4)**:
   - Added exact decimal TEXT columns (`open_txt`, `high_txt`, `low_txt`, `close_txt`) to `prices` and `MarketDataStore.get_raw_ohlcv_bars()`.
   - `data import-actions` now feeds real raw OHLC, real volume, and real ISIN as exact `Decimal` into `adjust_prices_strict()`, eliminating `open=close`, `volume=1`, `float`, and 4-place truncation.
5. **Member-scoped coverage (F5)**:
   - `_enforce_slice6_data_gates()` checks `assert_action_coverage()` strictly for PIT index members overlapping `[start_d, end_d]` via `get_members_in_range()`, not non-member rows in `prices`.
6. **Public-interface tests & adapter fixtures (F6)** and **Primary circular verification (F7)**:
   - Removed private-helper test imports (`_q6`, `_compute_price_multiplier`) from domain coverage evidence; raised `adapters/nse_corporate_actions.py` and `adapters/nifty_constituents.py` coverage >= 95% with recorded fixtures.
   - Directly verified SEBI `2765/2026` & `23843/2026` PDFs and NSE `CMTR73362`, `CMTR75479` (mock/go-live), `CMTR77754` (mock/go-live), `SURV77779`; marked unreachable `CMTR77355` (HTTP 404) and un-fetched `CMTR73845`/`CMTR74466` explicitly `UNVERIFIED` in `docs/DATA_SOURCES.md`.

## Consequences

- `P1` and `P2` are closed end-to-end through the real CLI `data import-actions` path as well as domain and `TradingFirm` layers.
- Operators must import bhavcopy + reviewed membership CSV + corporate actions CSV with an evidence `--manifest` before running production backtests/cycles.

