# ADR-0011: Mandatory Adjusted Metadata, Calendar-Backed Factor Verification, Exact Decimal Reads, Provider Receipts & Durable Order Recovery

- **Status**: Accepted (Slice 6c)
- **Date**: 2027-01-01
- **Branch**: `feat/slice-6-data-correctness` (PR #9)
- **Defects addressed**: Slice 6c F1–F5 plus `ImmutableSnapshotStore` ISIN serialization bug

## Decision

1. **Mandatory `adjusted_prices_meta` (F1)**:
   - `MarketDataStore.save_adjusted_bars()` rejects missing/blank `raw_input_hash`, `actions_input_hash`, or `adjustment_method`.
   - `TradingFirm._enforce_slice6_data_gates()` fails closed on missing/deleted `adjusted_prices_meta`, blank fields, either hash mismatch, or `adjustment_method` mismatch vs `corporate_actions_meta` and `strategy.dividend_adjustment`.
2. **Calendar-backed corporate-action factor verification (F2)**:
   - Added `MarketCalendar.previous_trading_day()` (pure stdlib).
   - Added `FactorVerificationStatus` (`VERIFIED`, `MISSING_CALENDAR_EVIDENCE`, `MISSING_EX_DATE_BAR`, `MISSING_PREV_SESSION_BAR`, `NON_ADJACENT_PREV_SESSION`, `FACTOR_MISMATCH`, `UNKNOWN_FACTOR`) and `FactorVerificationRecord` on `PriceAdjustmentResult`.
   - Production paths (`cli import-bhavcopy`, `cli import-actions`, `recompute_adjusted_prices`) pass `firm.calendar`. Missing calendar evidence, missing ex-date bar, missing prior-session bar, or non-adjacent prior session **exclude the symbol and emit an explicit review item** — never silently accepted. Legitimate non-CA market moves stay distinct inside `detect_unexplained_jumps()` (with optional Ed25519 `JumpWaiver`).
3. **Exact `Decimal` storage & snapshot integrity (F3 + bonus bug)**:
   - Added `benchmark.close_txt` and idempotent `backfill_decimal_text_columns()` (populates only empty `*_txt` from legacy `REAL`, never overwriting exact `TEXT`).
   - Updated `load_dataframes()` to populate `*_txt` and `benchmark.close_txt`; migrated all authoritative `TradingFirm` callers (`owner_close_all_positions`, `owner_decide_approval`, `run_cycle`, `get_status`, `_in_sample_snapshot_hash`, `_enforce_slice6_data_gates`) to exact `Decimal` readers (`get_latest_prices_decimal`, `get_benchmark_decimal`, `get_raw_date_bounds`).
   - Fixed `ImmutableSnapshotStore` to serialize and restore `isin` (defaulting `""` for legacy snapshots lacking the key) so `compute_bars_hash()` round-trips cleanly.
4. **Two-tier coverage provenance (F4)**:
   - Added `CoverageEvidenceKind` (`OPERATOR_ASSERTION` vs `PROVIDER_RECEIPT`) and canonical `compute_receipt_hash()`.
   - Operator-supplied manifests remain strictly `OPERATOR_ASSERTION` (rejected if claiming official provider API source; never described as proof of exchange completeness).
   - `NseCorporateActionsAdapter.fetch_for_symbols()` and `verify_provider_receipt_bundle()` bind `PROVIDER_RECEIPT` records to exact request URL, query parameters, `http_status == 200`, `retrieved_at <= clock.now_utc()`, symbols, and raw response SHA-256.
   - `strategy.require_provider_receipt` defaults to `false` in `paper` mode and is unconditionally forced `true` in `live` mode (`enforce_mode_safety()` and `_enforce_slice6_data_gates()`).
5. **Durable transaction recovery & `UNKNOWN_EXECUTION` (F5)**:
   - Added `BrokerOrderStatus` / `BrokerOrderLookupResult` and uncapped `BrokerPort.get_order_status(order_id)`.
   - Added `UNIQUE INDEX idx_dec_paper_fills_order_id` on `dec_paper_fills(order_id)` as defense in depth against double fills.
   - Expanded `order_idempotency` durably (`approval_id`, `updated_at`, `last_error`, `broker_status`) with states `CLAIMED`, `IN_FLIGHT`, `UNKNOWN_EXECUTION`, `EXECUTED`, `CONFIRMED_REJECTED`, `CONFIRMED_NOT_SUBMITTED`.
   - Eliminated capped `get_fills(limit=500)` blind release: `resolve_unresolved_orders()` queries `broker.get_order_status(order_id)` directly. `WORKING`, `UNAVAILABLE`, `NOT_FOUND` (post-submission), or lookup errors remain **`UNKNOWN_EXECUTION`** — never auto-released or auto-retried. Clearing requires explicit authenticated `OWNER` action (`OrderGate.owner_resolve_unknown()`, retaining audit row).
   - Added `close_all_positions()` error guard (`UNKNOWN_EXECUTION`), `IN_FLIGHT`/`UNKNOWN_EXECUTION` approval transitions, and `TradingFirm.recover_pending_approvals()`.

## Consequences

- No stale, missing-metadata, unverified-factor, float-rounded, or spoofed-receipt dataset can silently pass production gates.
- No uncertain order execution can be blindly released for duplicate submission even past 500 fills or process crashes.
- Live-mode execution remains disabled by default; no automated NSE scraping was introduced.

## Slice 6d Amendment (PR #9 Review Safeguards)

1. **Conditional `ApprovalQueue` transitions & pre-claim crash recovery**:
   - `ALLOWED_APPROVAL_TRANSITIONS` enforces explicit valid state transitions. `expire_stale()`, `decide()`, and `mark_execution_outcome()` execute conditional SQLite `UPDATE ... WHERE approval_id = ? AND status IN (...)` checks verifying `rowcount == 1`.
   - `TradingFirm.recover_pending_approvals()` scans both `order_idempotency` links and `ApprovalQueue.list_non_terminal()`, reconciling pre-claim `APPROVED` crashes with no idempotency row (`NOT_FOUND` → `BLOCKED` / `PRE_CLAIM_ABORTED`, `FILLED` → `EXECUTED`, `REJECTED` → `BLOCKED`, `WORKING`/`UNAVAILABLE`/error → `UNKNOWN_EXECUTION`).
2. **Owner override separated from broker-verified status**:
   - `mark_confirmed_not_submitted()` is restricted strictly to `WHERE status = 'CLAIMED'`.
   - `OrderGate.owner_resolve_unknown()` requires `confirm_not_filled=True`, non-empty `note`, and non-empty `evidence_ref` (hashed via SHA-256), calls `mark_owner_override_not_filled()` setting `status='OWNER_OVERRIDDEN_NOT_FILLED'` and `resolution_kind='OWNER_OVERRIDE'` without rewriting `broker_status`, keeps the original `idempotency_key` permanently blocked, and emits `owner_overrode_unknown_order` (`broker_verified=False`).
3. **Broker status & eventual-consistency contract**:
   - Formalized in `docs/BROKER_STATUS_CONTRACT.md` with reusable contract tests in `tests/test_broker_status_contract.py` (covering `DecimalPaperBroker` and an eventually-consistent fake broker through `NOT_FOUND → WORKING → UNAVAILABLE → FILLED` across restart).
4. **Fail-closed migration & multi-process concurrency**:
   - `DecimalPaperBroker._init_schema()` checks `GROUP BY order_id HAVING COUNT(*) > 1` before creating `idx_dec_paper_fills_order_id` and raises an actionable `RuntimeError` listing offending `order_id`s, counts, and remediation steps.
   - Added 6-process `spawn` concurrency tests verifying `SqliteIdempotencyStore.claim_and_consume()` admits exactly one winner per `idempotency_key` and per `approval_id`.

