# ADR-0005: Fail-Closed Web Dashboard Authentication (Slice 1 / F1)

- **Status**: Accepted (Slice 1)
- **Date**: 2026-12-31
- **Context**: Independent security review of `main` (`484b84c`) reproduced defect **F1**:
  `src/trading_firm/web/app.py` failed open whenever `TRADING_FIRM_OWNER_TOKEN` was unset or empty,
  leaving all read and mutating routes (including Kill Switch Reset and Close All Positions) open
  without credentials. Additionally, `app = create_app()` ran at import time, `web/app.py` read
  `firm._paper_broker_for_tests` directly for `/api/fills`, and list endpoints accepted unbounded
  `limit` values.

## Decision

1. **Hexagonal split**:
   - `trading_firm.domain.web_auth` (pure stdlib, zero third-party/I/O/wall-clock imports):
     `AuthConfig`, `Session`, `LoginLimiter` (using `ClockPort`), `WebAuthService`,
     `validate_password_policy`, `validate_bind_host`, `verify_csrf`.
   - `trading_firm.ports.auth`: `PasswordHasherPort`, `TotpVerifierPort`, `SessionStorePort`.
   - `trading_firm.adapters.web_auth`: `Argon2PasswordHasher` (`argon2id`, m=64 MiB, t=3, p=4),
     `PyOtpVerifier` (RFC 6238, 6-digit, 30s with strict monotonic time-step replay defence),
     `SqliteSessionStore` (WAL, stores ONLY SHA-256 hashes of session IDs).
2. **Fail-closed startup & bind guard**:
   - Remove module-level `app = create_app()`.
   - `create_app(firm, *, auth_service=...)` raises `AuthConfigError` if `auth_service` is `None`.
   - `trading-firm serve` validates owner env vars and calls `validate_bind_host()` to refuse
     non-loopback binds (`0.0.0.0`, etc.) unless `TRADING_FIRM_ALLOW_PUBLIC_BIND=true` AND
     `TRADING_FIRM_COOKIE_SECURE=true`.
   - `trading-firm auth init-owner` provisions an argon2id hash and random base32 TOTP secret
     without persisting plaintext passwords to disk.
3. **Route protection matrix**:
   - Public: `GET /api/health` (minimal `{"ok": true}` only), `GET /` (static shell with login
     overlay), `POST /api/auth/login`.
   - Authenticated session cookie (`HttpOnly; SameSite=Strict; Secure` by default): every read
     route (`/api/auth/me`, `/api/status`, `/api/cycle/latest`, `/api/backtest/latest`,
     `/api/approvals`, `/api/fills`, `/api/audit`).
   - Authenticated session + constant-time `X-CSRF-Token`: every mutating route (`/api/cycle/run`,
     `/api/backtest/in-sample`, `/api/backtest/run`, `/api/approvals/{id}/decide`,
     `/api/kill-switch/trigger`, `/api/auth/step-up`, `/api/auth/logout`).
   - Step-up TOTP (fresh unused code within `step_up_window_seconds`) + typed confirmation:
     - `POST /api/kill-switch/reset` requires `"CONFIRM RESET"`.
     - `POST /api/positions/close-all` requires `"CONFIRM CLOSE ALL"`.
   - Emergency stop (`POST /api/kill-switch/trigger`) deliberately does NOT require step-up so the
     Owner can halt immediately during an incident.
4. **Hardening extras**:
   - Response headers: CSP with `frame-ancestors 'none'`, `X-Frame-Options: DENY`,
     `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and
     `Cache-Control: no-store` on `/api/*`.
   - Pagination limits clamped to `1 <= limit <= 200` on `/api/approvals`, `/api/fills`, `/api/audit`.
   - Read-only fills exposed via `TradingFirm.get_fills()` -> `OrderGate.get_fills()`, eliminating
     `_paper_broker_for_tests` from `web/app.py`.

## Consequences

- Unauthenticated requests to any operational endpoint return `401`.
- Missing/wrong CSRF returns `403`. Replayed TOTP codes return `401`. Brute-force login attempts
  lock out with `429`.
- Existing deployments must run `trading-firm auth init-owner` and export the generated variables
  before calling `trading-firm serve`.
- **Note for Slice 2/4/6**: Legacy `control/` and `broker/paper.py` are still wired into
  `TradingFirm` (Slice 2 replaces them via `build_control_plane()` and adds Ed25519 owner order
  signatures). `PyOtpVerifier._last_used_step` is in-memory; persisting last used TOTP step in
  SQLite is tracked as a follow-up hardening item so replay protection survives process restarts.
