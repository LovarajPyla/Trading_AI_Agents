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

## Consequences

- `P1` and `P2` are closed at both the domain and `TradingFirm` orchestration layers.
- Operators must import bhavcopy + reviewed membership CSV + corporate actions CSV before running production backtests/cycles.
