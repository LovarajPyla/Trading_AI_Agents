# ADR-0002: Signed, Externally Anchored Append-Only Audit Log

- **Status**: Accepted (Phase 1 Hardening)
- **Date**: 2026-12-31

## Decision
Sign every audit entry with HMAC-SHA256 using `AUDIT_SIGNING_KEY` from `SecretProviderPort`, chain `prev_hash → entry_hash` inside SQLite with `UPDATE`/`DELETE` abort triggers, and publish every chain head to an external `AuditAnchorPort` (default `AppendOnlyFileAnchor` stored separately with `0o600` permissions and `fsync`).

## Consequences
- Dropping DB triggers and recomputing hashes from `GENESIS` is detected by both the secret HMAC key and the external anchor mismatch.
- Tail truncation is detected when `db_max_seq < anchor.seq`.
