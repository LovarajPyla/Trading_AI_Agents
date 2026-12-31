# ADR-0007: Exchange Calendar Freshness, UTC Kill-Switch Error Window, No Implicit Self-Sign & Strict CI (Slice 3 / B1, B4–B7)

- **Status**: Accepted (Slice 3)
- **Date**: 2026-12-31
- **Context**: Independent review of `HEAD f854e3c` verified:
  - **B1**: `agents/firm.py` stamped `OrderRequest.data_timestamp=now_utc`, making the stale-data check unable to fail even when the latest bar was 6 months old (`2026-06-12` vs `2026-12-31`).
  - **B4**: `control_view.to_schema_kill_state()` passed `consecutive_errors=...` instead of `error_streak`, silently dropped by Pydantic.
  - **B5**: `domain/kill_switch.py` persisted `time.monotonic()` floats across restarts.
  - **B6**: `owner_decide_approval()` fell back to a server-held signing key without an explicit paper-only opt-in and mutated approval status to `APPROVED` before verifying the Ed25519 signature.
  - **B7**: Duplicate `OrderSide` enum, direct `datetime.now`/`time.monotonic` calls in `control/` and `agents/`, `mypy` only checking `domain/` & `ports/`, and `pip-audit --strict || true`.

## Decision

1. **Exchange calendar & true bar timestamps (B1)**:
   - Added `ports/calendar.py` (`MarketCalendarPort`), pure stdlib `domain/calendar.py` (`MarketCalendar`, `check_eod_freshness`), `adapters/calendar_yaml.py`, and versioned `config/calendars/nse_eq.yaml` citing official circulars `NSE/CMTR/71775` (2026) and `NSE/CMTR/78111` (2027), with `verify_before_live: true`.
   - `TradingFirm.run_cycle()` checks 30-day forward calendar coverage and EOD session freshness before proposing orders (`BLOCKED_CALENDAR_COVERAGE` / `BLOCKED_STALE_DATA`, tripping the kill switch in `live` mode).
   - `OrderRequest.data_timestamp` is set strictly to `calendar.session_close_utc(latest_bar_day)`, never `now_utc`.
2. **Error streak & UTC wall-clock window (B4, B5)**:
   - `to_schema_kill_state()` now sets `error_streak=len(state.error_timestamps_utc)`.
   - `KillSwitchState` persists ISO-8601 UTC timestamps (`error_timestamps_utc`) via `ClockPort.now_utc()`. Legacy `error_timestamps_mono` arrays are safely discarded on read because monotonic floats are meaningless across restarts.
3. **No implicit server self-signing & verify-before-decide (B6)**:
   - Added `firm.allow_dev_self_sign: bool = False`. Live mode refuses startup if `True`. Paper mode only creates an ephemeral signer when explicitly opted in, emitting a `WARNING` audit event (`dev_self_signed_approval`) on every self-sign.
   - `owner_decide_approval()` now verifies the Ed25519 signature **before** calling `approvals.decide(..., approve=True)`.
4. **Canonical `OrderSide`, `ClockPort` injection & strict CI (B7)**:
   - `models/schemas.py` re-exports `domain.types.OrderSide` as the single canonical enum.
   - `ClockPort` is injected into `ApprovalQueue`, `BudgetTracker`, and `DepartmentRunner`.
   - `.github/workflows/ci.yml` now runs `mypy --strict src/trading_firm` over the entire package, blocking `pip-audit --strict --skip-editable` (no `|| true`), and `--cov-branch --cov-fail-under=100` on `order_gate`, `risk_checks`, `web_auth`, and `calendar`.

## Consequences

- `mypy --strict src/trading_firm` now passes across all source files with zero errors.
- Any stale bar or missing 30-day holiday coverage stops proposals cleanly before reaching the departments or broker.
- **Note**: In Slice 3 we also keep `allow_dev_self_sign: false` in `config/firm.yaml`; operators running local paper demos must either configure `TRADING_FIRM_OWNER_PUBLIC_KEY` (recommended) or explicitly set `allow_dev_self_sign: true` in their local config.
