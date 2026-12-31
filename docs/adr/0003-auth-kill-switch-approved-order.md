# ADR-0003: Authenticated Actors, Split KillSwitch Interfaces, and Signed ApprovedOrder

- **Status**: Accepted (Phase 1 Hardening)
- **Date**: 2026-12-31

## Decision
1. Replace bare `ActorType` parameters on privileged operations with HMAC-signed, expiring, scoped `AuthenticatedActor` tokens (distinct keys for `OWNER` vs agents/control layer).
2. Split `KillSwitch` into `KillSwitchReader`, `KillSwitchTrigger`, and `KillSwitchReset` protocols so only the Owner composition path holds reset authority.
3. Require `ApprovedOrder` (canonical `order_digest`, `owner_signature`, single-use `approval_id` consumed atomically in SQLite, `approved_at`/`expires_at`) on `OrderGate.execute()`.
4. Centralize all auto-trip behavior in `domain/auto_trip.py` with a rolling monotonic error window.

## Consequences
- Eliminates confused-deputy spoofing, approval replay, and accidental cross-process/scattered auto-trip drift.
