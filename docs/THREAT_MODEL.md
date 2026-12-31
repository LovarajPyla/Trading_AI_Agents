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

## Residual Risks (Tracked for Phase 5)
- Same-host anchor file protects against DB-only compromise, not full root host compromise. Phase 5 adds off-host immutable anchoring (e.g., S3 Object Lock / remote webhook) behind the same `AuditAnchorPort`.
- Real NSE/SEBI static IP, daily session logout, and holiday calendar updates must be verified before any live capital deployment.
