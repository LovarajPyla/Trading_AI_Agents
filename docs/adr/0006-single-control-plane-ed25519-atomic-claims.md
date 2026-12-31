# ADR-0006: Single Hardened Control Plane, Ed25519 Owner Signatures & Atomic Claims (Slice 2 / F2)

- **Status**: Accepted (Slice 2)
- **Date**: 2026-12-31
- **Context**: Independent review of `main` (`484b84c`) reproduced defect **F2**: two parallel
  implementations existed (`build_control_plane()` in `bootstrap.py` vs legacy
  `control/{order_gate,kill_switch,audit_log}.py` and `broker/paper.py`). `TradingFirm`, agents,
  CLI, and the FastAPI app still ran the legacy float-based layer with boolean `owner_approved=True`,
  server-assigned `ActorType.OWNER`, symmetric HMAC order approvals, and separate non-transactional
  idempotency/approval tables.

## Decision

1. **Single control plane**:
   - `TradingFirm.__init__` now calls `bootstrap.build_control_plane()` exclusively.
   - `CEOAgent`, `DepartmentRunner`, `ApprovalQueue`, and `BudgetTracker` depend on hexagonal
     `AuditLogPort` (`SqliteAuditLog` + `AppendOnlyFileAnchor`) and split `KillSwitchReader` /
     `KillSwitchTrigger` views. `KillSwitchReset` stays strictly inside `TradingFirm._owner_handle`.
   - `TradingFirm._paper_broker_for_tests` is removed.
   - Deleted legacy modules: `control/order_gate.py`, `control/kill_switch.py`,
     `control/audit_log.py`, `broker/paper.py`. Enforced by AST check in
     `tests/test_architecture.py`.
2. **Ed25519 Owner-side order approval verification**:
   - Added `cryptography>=43.0`, `ports/signing.py` (`SignatureVerifierPort`), and
     `adapters/signing_ed25519.py` (`Ed25519SignatureVerifier` public-key-only + local owner-side
     `Ed25519OwnerSigner`).
   - Signed canonical payload binds `approval_id`, `order_digest`, `mode`, `account`,
     `approved_by`, `approved_at`, `valid_from`, and `expires_at`.
   - `OrderGate` holds **only** the public key verifier (`ApprovalVerifier`). HMAC-SHA256 is
     reserved for the audit chain and internal actor identity tokens.
   - When `TRADING_FIRM_OWNER_PUBLIC_KEY` is configured (and always in `live` mode), the server
     holds NO private signing key and rejects approvals without a valid external Ed25519 envelope
     (`403`). In `paper` mode only, an ephemeral in-memory keypair is generated if no public key is
     configured so local demos/tests remain runnable.
3. **Atomic single-transaction claim + approval consumption & UNKNOWN resolution**:
   - `SqliteIdempotencyStore.claim_and_consume()` runs inside ONE SQLite `BEGIN IMMEDIATE`
     transaction covering both `order_idempotency` and `used_approvals`, rolling back both on any
     conflict.
   - On broker execution exception, the key transitions to `UNKNOWN` (never auto-retried or
     silently deleted). `OrderGate.resolve_unresolved_orders()` queries the broker ledger to
     reconcile `CLAIMED`/`UNKNOWN` entries to `EXECUTED` or `RELEASED`.

## Consequences

- Only one `OrderGate`, `KillSwitchService`, `SqliteAuditLog`, and `DecimalPaperBroker` exist.
- Execution pre-screening no longer fabricates `owner_approved=True`; it validates unsigned
  previews and checks all non-approval rules honestly.
- `trading-firm auth keygen` generates Ed25519 keypairs for owner-side signing.
- **Deferred to later slices**: Slice 3 (F3 real bar `data_timestamp` + `MarketCalendarPort`),
  Slice 4 (F4 date-aware veto + F5 preventive sealed holdout), Slice 5 (F6 real NSE data &
  `MarketProfile`), Slice 6 (remaining F7, SQLite TOTP replay persistence, CI tightening, header).
