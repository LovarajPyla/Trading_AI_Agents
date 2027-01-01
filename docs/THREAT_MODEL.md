# Phase 1 Threat Model — AI Trading Firm

## Assets Protected
1. Brokerage credentials and order-execution capability (held solely by `OrderGate`'s private `BrokerPort`).
2. Kill switch state (`data/kill_switch.state`, mode `0600`, fail-closed).
3. Signed append-only audit log (`data/trading_firm.db`) and external anchor (`data/audit_anchors.jsonl`).
4. Owner approval integrity (`OWNER_APPROVAL_KEY` HMAC-SHA256 signatures over `ApprovedOrder`).
5. Risk limits and capital preservation caps (`Decimal`-exact).

## Threats & Mitigations

| Threat | Mitigation Implemented in Phase 1 |
|---|---|
| Compromised LLM / prompt injection tries to send orders directly | `OrderGate` is the sole holder of `BrokerPort`; no agent receives broker credentials. External news/filings wrapped as `<untrusted_data>` and scanned by `injection_guard.py`. |
| Rogue caller spoofs `ActorType.OWNER` to reset kill switch or close all positions | Bare enums are no longer trusted. `AuthenticatedActor` tokens carry HMAC-SHA256 signatures (separate `OWNER_SIGNING_KEY` vs `ACTOR_SIGNING_KEY`), expiry, and scoped permissions. |
| Agent holds reset capability on kill switch | Split interfaces (ISP): `KillSwitchReader`, `KillSwitchTrigger`, and `KillSwitchReset`. Only the Owner bootstrap path receives `KillSwitchReset`. |
| Replayed, forged, modified, or expired order approval | `OrderGate.execute()` requires a signed `ApprovedOrder` (`owner_signature`, canonical `order_digest`, single-use `approval_id` consumed atomically in SQLite, `approved_at`/`expires_at` checked against injected `ClockPort`). |
| Process restart causes duplicate order submission | Default `SqliteIdempotencyStore` with `PRIMARY KEY (idempotency_key)` and `CLAIMED → EXECUTED/RELEASED` lifecycle. |
| Kill switch file deleted, corrupted, or loosened permissions | `FileKillSwitchStore` enforces `O_NOFOLLOW`, `0o700` dir, `0o600` file via `os.open` + `fsync` + atomic replace; any missing/corrupt/symlink/world-readable state fails closed to `ARMED`. |
| Attacker drops SQLite triggers and rebuilds audit chain | Entries are HMAC-SHA256 signed with `AUDIT_SIGNING_KEY` AND anchored to an external `0o600` append-only file (`AppendOnlyFileAnchor`). Tail truncation or full DB rewrite fails `verify_integrity()`. |
| Accidental live trading | Paper mode is the default. Live mode fails fast unless `firm.mode == "live"`, `firm.live_acknowledged == true`, `TRADING_FIRM_LIVE_CONFIRM == "I_ACCEPT_REAL_RISK"`, and all dedicated signing env keys are explicitly provided. |
| Secrets leaked to logs | `logging_json.py` emits structured JSON and redacts known secret values plus regex patterns (`sk-*`, `ghp_*`, `Bearer *`, `password`, `api_key`, `token`). |
| Floating-point rounding drift in risk/fees | `Decimal` everywhere in `domain/`, `costs.py`, `paper.py`, and `OrderGate` with exact SQLite `TEXT` storage and YAML string parsing. |
| Out-of-hours, circuit-band, oversized, or unreconciled orders | Composable `RiskCheck` functions enforce NSE cash hours (09:15–15:30 IST + holiday list), price bands, max order value (INR), and mandatory pre-trade broker reconciliation freshness & match. |
| Missing/tampered `adjusted_prices_meta` or wrong adjustment method (Slice 6c F1) | `save_adjusted_bars()` rejects missing metadata; `_enforce_slice6_data_gates()` fails closed on absent row, blank fields, `raw_input_hash`/`actions_input_hash` mismatch, or `adjustment_method` mismatch vs config and `corporate_actions_meta`. |
| Unverified corporate-action factors when ex-date/prior-session bar or calendar is missing (Slice 6c F2) | `adjust_prices_strict()` requires `MarketCalendar` coverage and exact adjacent previous trading session; emits explicit `FactorVerificationStatus` (`MISSING_CALENDAR_EVIDENCE`, `MISSING_EX_DATE_BAR`, `MISSING_PREV_SESSION_BAR`, `NON_ADJACENT_PREV_SESSION`, `FACTOR_MISMATCH`) and excludes the symbol instead of silently accepting. |
| Precision loss from legacy SQLite `REAL` columns or snapshot ISIN drop (Slice 6c F3) | Authoritative reads use exact `TEXT` columns (`get_latest_prices_decimal`, `get_benchmark_decimal`, `get_raw_ohlcv_bars`) with safe additive backfill. `ImmutableSnapshotStore` serializes and verifies `isin` inside `compute_bars_hash()`. |
| Operator-authored coverage manifest spoofing official exchange API proof (Slice 6c F4) | Two-tier `CoverageEvidenceKind`: operator manifests are strictly `OPERATOR_ASSERTION` (impersonating provider sources rejected). `PROVIDER_RECEIPT` binds URL, query params, HTTP `200`, `retrieved_at`, symbols, and raw response SHA-256. Live mode unconditionally enforces `require_provider_receipt=true`. |
| Mid-flight crash or capped fill window (`limit=500`) causing blind order release & double fill (Slice 6c F5) | Durable `CLAIMED → IN_FLIGHT → UNKNOWN_EXECUTION/EXECUTED/CONFIRMED_REJECTED/CONFIRMED_NOT_SUBMITTED/OWNER_OVERRIDDEN_NOT_FILLED` state machine; uncapped `BrokerPort.get_order_status(order_id)`; `UNIQUE(order_id)` index on `dec_paper_fills` with fail-closed duplicate pre-check. `UNKNOWN_EXECUTION` is never auto-released or retried. |
| Race conditions or pre-claim crash leaving inconsistent approval rows, or owner assertion disguised as broker truth (Slice 6d) | Conditional `UPDATE ... WHERE status IN (...)` (`rowcount == 1`) on `ApprovalQueue`; `recover_pending_approvals()` scans both idempotency links and unlinked non-terminal approvals; `owner_resolve_unknown()` requires `evidence_ref` + SHA-256 hash, sets `OWNER_OVERRIDDEN_NOT_FILLED` (`resolution_kind='OWNER_OVERRIDE'`, `broker_verified=False`) without falsifying `broker_status='NOT_FOUND'`, and keeps original key permanently blocked. See `docs/BROKER_STATUS_CONTRACT.md`. |

## Residual Risks (Tracked for Later Phases)
- Same-host anchor file protects against DB-only compromise, not full root host compromise. Phase 5 adds off-host immutable anchoring (e.g., S3 Object Lock / remote webhook) behind the same `AuditAnchorPort`.
- Real NSE/SEBI static IP, daily session logout, Algo-ID registration, and holiday calendar updates must be verified before any live capital deployment.
- Live broker `get_order_status()` adapter semantics (e.g., eventual consistency windows) must be contract-tested against each concrete broker API before live enablement.
