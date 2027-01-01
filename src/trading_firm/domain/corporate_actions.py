"""Pure-stdlib corporate actions, ISIN identity chaining, strict price adjuster, and position CA math.

Zero third-party imports, zero I/O, zero wall-clock calls. All prices/ratios are exact Decimal.

Safety rules enforced here (Slice 6):
- Never guess factors: rights, demergers, and schemes without explicit numeric factors exclude
  the symbol and emit a review item instead of fabricating prices.
- Cross-check split/bonus/rights factors against ``ex-date open / previous close`` (never
  ``PrvsClsgPric``); block the symbol when observed and parsed factors diverge beyond tolerance.
- Track fetch coverage per ``(symbol, start_date, end_date)``: zero rows is valid only when
  covered; missing coverage fails closed.
- Chain symbols AND ISINs into one continuous security identity timeline.
- Record-date-only actions (no ``ex_date``) are flagged for per-symbol lookup rather than guessed.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum

from trading_firm.domain.calendar import MarketCalendar

_Q4 = Decimal("0.0001")
_Q6 = Decimal("0.000001")
_ZERO = Decimal("0")
_ONE = Decimal("1")
_HUNDRED = Decimal("100")

DIVIDENDS_EXCLUDED_METHOD = "split_bonus_rights_adjusted_dividends_excluded"
TOTAL_RETURN_METHOD = "split_bonus_rights_dividend_total_return_adjusted"


class CorporateActionCoverageError(ValueError):
    """Raised when corporate-action fetch coverage is missing for a symbol or date range."""


class CorporateActionDataError(ValueError):
    """Raised when a corporate action lacks verifiable factors or fails cross-checking."""


class CorporateActionType(StrEnum):
    SPLIT = "SPLIT"
    BONUS = "BONUS"
    RIGHTS = "RIGHTS"
    DIVIDEND = "DIVIDEND"
    MERGER = "MERGER"
    DEMERGER = "DEMERGER"
    SYMBOL_CHANGE = "SYMBOL_CHANGE"


@dataclass(frozen=True)
class RawBar:
    """Actual traded unadjusted OHLCV bar — used strictly for order sizing and fills."""

    trade_date: date
    symbol: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    isin: str = ""


@dataclass(frozen=True)
class AdjustedBar:
    """Backward-adjusted OHLCV bar — used strictly for signals and backtest returns."""

    trade_date: date
    symbol: str
    canonical_id: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    adjustment_factor: Decimal
    isin: str = ""


@dataclass(frozen=True)
class SecurityIdentityLink:
    """Links an old (symbol, ISIN) to a new (symbol, ISIN) effective on ``effective_date``."""

    old_symbol: str
    new_symbol: str
    effective_date: date
    old_isin: str = ""
    new_isin: str = ""


@dataclass(frozen=True)
class CorporateActionRecord:
    """Typed corporate action with provenance metadata and optional record-date-only support."""

    symbol: str
    action_type: CorporateActionType
    ex_date: date | None = None
    record_date: date | None = None
    isin: str = ""
    ratio_num: Decimal | None = None
    ratio_den: Decimal | None = None
    subscription_price: Decimal | None = None
    cash_amount: Decimal = _ZERO
    new_symbol: str | None = None
    new_isin: str | None = None
    source: str = ""
    retrieved_at: datetime | None = None
    content_hash: str = ""
    note: str = ""


class CoverageEvidenceKind(StrEnum):
    """Distinguishes self-declared operator assertions from verifiable provider receipts (F4)."""

    OPERATOR_ASSERTION = "OPERATOR_ASSERTION"
    PROVIDER_RECEIPT = "PROVIDER_RECEIPT"


def compute_receipt_hash(
    *,
    provider: str,
    request_url: str,
    request_params: dict[str, str],
    http_status: int,
    retrieved_at: datetime,
    symbols: Sequence[str],
    start_date: date,
    end_date: date,
    response_sha256: str,
) -> str:
    """Canonical SHA-256 binding provider request metadata, parameters, and response digest."""
    payload = {
        "provider": provider.strip(),
        "request_url": request_url.strip(),
        "request_params": {str(k): str(v) for k, v in sorted(request_params.items())},
        "http_status": http_status,
        "retrieved_at": retrieved_at.isoformat(),
        "symbols": sorted({s.strip().upper() for s in symbols if s.strip()}),
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "response_sha256": response_sha256.strip().lower(),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ActionCoverageRecord:
    """Proof of corporate-action query coverage for ``symbol`` over ``[start_date, end_date]``."""

    symbol: str
    start_date: date
    end_date: date
    row_count: int
    source: str
    retrieved_at: datetime
    content_hash: str
    evidence_kind: CoverageEvidenceKind = CoverageEvidenceKind.OPERATOR_ASSERTION
    receipt_hash: str = ""


@dataclass(frozen=True)
class JumpFlag:
    """Single-day price jump on adjusted prices not explained by a recorded corporate action."""

    symbol: str
    trade_date: date
    prev_close: Decimal
    curr_close: Decimal
    change_pct: Decimal
    reason: str


@dataclass(frozen=True)
class JumpWaiver:
    """Signed, audited waiver allowing a specific reviewed price jump past the jump gate (F2)."""

    symbol: str
    trade_date: date
    reason: str
    approved_by: str
    signature: str
    waived_at: datetime


def jump_waiver_signing_bytes(waiver: JumpWaiver) -> bytes:
    """Canonical bytes signed by the owner Ed25519 key for a JumpWaiver."""
    payload = {
        "kind": "jump_waiver",
        "symbol": waiver.symbol.upper(),
        "trade_date": waiver.trade_date.isoformat(),
        "reason": waiver.reason,
        "approved_by": waiver.approved_by,
        "waived_at": waiver.waived_at.isoformat(),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def compute_raw_inputs_hash(raw_bars: Sequence[RawBar]) -> str:
    """Deterministic SHA-256 over exact Decimal raw bars including ISIN (F3)."""
    payload = [
        [
            b.trade_date.isoformat(),
            b.symbol.upper(),
            b.isin.upper(),
            str(b.open),
            str(b.high),
            str(b.low),
            str(b.close),
            b.volume,
        ]
        for b in sorted(raw_bars, key=lambda x: (x.trade_date, x.symbol.upper(), x.isin.upper()))
    ]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode("utf-8")).hexdigest()


def compute_actions_inputs_hash(actions: Sequence[CorporateActionRecord]) -> str:
    """Deterministic SHA-256 over corporate action records (F3)."""
    payload = [
        [
            a.symbol.upper(),
            a.isin.upper(),
            a.action_type.value,
            a.ex_date.isoformat() if a.ex_date else "",
            a.record_date.isoformat() if a.record_date else "",
            str(a.ratio_num) if a.ratio_num is not None else "",
            str(a.ratio_den) if a.ratio_den is not None else "",
            str(a.subscription_price) if a.subscription_price is not None else "",
            str(a.cash_amount),
            (a.new_symbol or "").upper(),
            (a.new_isin or "").upper(),
        ]
        for a in sorted(
            actions,
            key=lambda x: (
                x.symbol.upper(),
                x.ex_date.isoformat() if x.ex_date else "",
                x.action_type.value,
                x.isin.upper(),
            ),
        )
    ]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode("utf-8")).hexdigest()


class FactorVerificationStatus(StrEnum):
    """Outcome of verifying a parsed SPLIT/BONUS/RIGHTS factor against market bars."""

    VERIFIED = "VERIFIED"
    MISSING_CALENDAR_EVIDENCE = "MISSING_CALENDAR_EVIDENCE"
    MISSING_EX_DATE_BAR = "MISSING_EX_DATE_BAR"
    MISSING_PREV_SESSION_BAR = "MISSING_PREV_SESSION_BAR"
    NON_ADJACENT_PREV_SESSION = "NON_ADJACENT_PREV_SESSION"
    FACTOR_MISMATCH = "FACTOR_MISMATCH"
    UNKNOWN_FACTOR = "UNKNOWN_FACTOR"


@dataclass(frozen=True)
class FactorVerificationRecord:
    """Explicit verification evidence emitted for every SPLIT/BONUS/RIGHTS action."""

    symbol: str
    action_type: CorporateActionType
    ex_date: date
    status: FactorVerificationStatus
    expected_factor: Decimal | None = None
    observed_ratio: Decimal | None = None
    prev_bar_date: date | None = None
    detail: str = ""


@dataclass(frozen=True)
class PriceAdjustmentResult:
    """Output of ``adjust_prices_strict`` preserving raw bars unmodified."""

    adjusted_bars: tuple[AdjustedBar, ...]
    excluded_symbols: dict[str, str]
    factor_mismatches: tuple[str, ...]
    record_date_only_symbols: tuple[str, ...]
    review_required: tuple[str, ...]
    adjustment_method: str
    factor_verifications: tuple[FactorVerificationRecord, ...] = ()


@dataclass(frozen=True)
class PositionAdjustment:
    """Result of applying a corporate action to a live/paper broker position."""

    symbol: str
    new_symbol: str
    quantity: int
    avg_cost: Decimal
    applied: bool
    reason: str


def _q4(val: Decimal) -> Decimal:
    return val.quantize(_Q4, rounding=ROUND_HALF_UP)


def _q6(val: Decimal) -> Decimal:
    return val.quantize(_Q6, rounding=ROUND_HALF_UP)


def build_identity_resolver(
    links: Sequence[SecurityIdentityLink],
) -> tuple[dict[str, str], dict[str, str]]:
    """Build forward rename maps for symbols and ISINs sorted chronologically."""
    sym_map: dict[str, str] = {}
    isin_map: dict[str, str] = {}
    for link in sorted(links, key=lambda lnk: lnk.effective_date):
        old_s = link.old_symbol.upper()
        new_s = link.new_symbol.upper()
        if old_s and new_s and old_s != new_s:
            sym_map[old_s] = new_s
        old_i = link.old_isin.upper()
        new_i = link.new_isin.upper()
        if old_i and new_i and old_i != new_i:
            isin_map[old_i] = new_i
    return sym_map, isin_map


def resolve_canonical_symbol(symbol: str, sym_map: dict[str, str]) -> str:
    """Follow a chain of symbol renames to the latest canonical ticker (cycle-safe)."""
    cur = symbol.upper()
    seen: set[str] = {cur}
    while cur in sym_map:
        nxt = sym_map[cur]
        if nxt in seen:
            break
        seen.add(nxt)
        cur = nxt
    return cur


def resolve_canonical_isin(isin: str, isin_map: dict[str, str]) -> str:
    """Follow a chain of ISIN replacements to the latest canonical ISIN (cycle-safe)."""
    cur = isin.upper()
    if not cur:
        return ""
    seen: set[str] = {cur}
    while cur in isin_map:
        nxt = isin_map[cur]
        if nxt in seen:
            break
        seen.add(nxt)
        cur = nxt
    return cur


def assert_action_coverage(
    symbols: Iterable[str],
    start_date: date,
    end_date: date,
    coverage_records: Sequence[ActionCoverageRecord],
    *,
    require_provider_receipt: bool = False,
) -> None:
    """Fail closed if any required symbol lacks contiguous corporate-action fetch coverage.

    Note: ``row_count == 0`` IS valid when covered; absence of a coverage record raises.
    When ``require_provider_receipt=True``, only ``PROVIDER_RECEIPT`` records with a
    non-empty ``receipt_hash`` satisfy coverage (F4).
    """
    eligible = (
        [
            rec
            for rec in coverage_records
            if rec.evidence_kind == CoverageEvidenceKind.PROVIDER_RECEIPT and bool(rec.receipt_hash.strip())
        ]
        if require_provider_receipt
        else list(coverage_records)
    )
    by_sym: dict[str, list[tuple[date, date]]] = {}
    for rec in eligible:
        by_sym.setdefault(rec.symbol.upper(), []).append((rec.start_date, rec.end_date))

    gaps: list[str] = []
    for raw_sym in sorted({s.upper() for s in symbols}):
        ranges = sorted(by_sym.get(raw_sym, []))
        if not ranges:
            if require_provider_receipt:
                gaps.append(
                    f"{raw_sym}: no verified PROVIDER_RECEIPT coverage (OPERATOR_ASSERTION rejected)"
                )
            else:
                gaps.append(f"{raw_sym}: no coverage record")
            continue
        cur_end: date | None = None
        for rs, re in ranges:
            if re < start_date or rs > end_date:
                continue
            if cur_end is None:
                if rs > start_date:
                    gaps.append(f"{raw_sym}: missing {start_date.isoformat()}..{(rs - timedelta(days=1)).isoformat()}")
                    break
                cur_end = re
            elif rs <= cur_end + timedelta(days=1):
                if re > cur_end:
                    cur_end = re
            else:
                gaps.append(
                    f"{raw_sym}: gap {(cur_end + timedelta(days=1)).isoformat()}..{(rs - timedelta(days=1)).isoformat()}"
                )
                break
        if cur_end is None:
            gaps.append(f"{raw_sym}: coverage does not overlap {start_date.isoformat()}..{end_date.isoformat()}")
        elif cur_end < end_date and not any(g.startswith(f"{raw_sym}:") for g in gaps):
            gaps.append(f"{raw_sym}: missing {(cur_end + timedelta(days=1)).isoformat()}..{end_date.isoformat()}")

    if gaps:
        raise CorporateActionCoverageError(
            "Corporate-action fetch coverage incomplete (zero rows is valid only when covered): "
            + "; ".join(gaps)
        )


def _compute_price_multiplier(
    act: CorporateActionRecord,
    prev_close: Decimal | None,
) -> tuple[Decimal | None, Decimal, str]:
    """Return ``(price_mult, vol_mult, error_reason)`` without guessing unknown factors."""
    if act.action_type in {CorporateActionType.SPLIT, CorporateActionType.BONUS}:
        if act.ratio_num is None or act.ratio_den is None or act.ratio_num <= _ZERO or act.ratio_den <= _ZERO:
            return None, _ONE, f"{act.action_type.value} missing valid positive ratio"
        return act.ratio_den / act.ratio_num, act.ratio_num / act.ratio_den, ""

    if act.action_type == CorporateActionType.RIGHTS:
        if (
            act.ratio_num is None
            or act.ratio_den is None
            or act.ratio_num <= _ZERO
            or act.ratio_den <= _ZERO
            or act.subscription_price is None
            or act.subscription_price < _ZERO
        ):
            return None, _ONE, "RIGHTS missing explicit ratio or subscription price (refusing to guess)"
        if prev_close is None or prev_close <= _ZERO:
            return None, _ONE, "RIGHTS missing prior close for TERP computation"
        terp = (prev_close * act.ratio_den + act.subscription_price * act.ratio_num) / (
            act.ratio_den + act.ratio_num
        )
        return terp / prev_close, _ONE, ""

    if act.action_type in {CorporateActionType.DEMERGER, CorporateActionType.MERGER}:
        if act.ratio_num is None or act.ratio_den is None or act.ratio_num <= _ZERO or act.ratio_den <= _ZERO:
            return None, _ONE, f"{act.action_type.value} has unknown factor (refusing to guess)"
        return act.ratio_den / act.ratio_num, act.ratio_num / act.ratio_den, ""

    # Exhaustive for CorporateActionType.DIVIDEND (SYMBOL_CHANGE is skipped by caller).
    if act.cash_amount > _ZERO and prev_close is not None and prev_close > act.cash_amount:
        return (prev_close - act.cash_amount) / prev_close, _ONE, ""
    return _ONE, _ONE, ""


def _verify_factor_against_bars(
    *,
    display_sym: str,
    act: CorporateActionRecord,
    ex_d: date,
    p_mult: Decimal,
    prev_bars: Sequence[RawBar],
    ex_bars: Sequence[RawBar],
    calendar: MarketCalendar | None,
    factor_tolerance_pct: Decimal,
) -> FactorVerificationRecord:
    """Strictly verify a SPLIT/BONUS/RIGHTS factor against adjacent raw bars and calendar."""
    if calendar is None or not (calendar.coverage_start <= ex_d <= calendar.coverage_end):
        return FactorVerificationRecord(
            symbol=display_sym,
            action_type=act.action_type,
            ex_date=ex_d,
            status=FactorVerificationStatus.MISSING_CALENDAR_EVIDENCE,
            expected_factor=_q6(p_mult),
            detail=f"{display_sym} ({ex_d.isoformat()}): calendar evidence missing for {act.action_type.value} verification",
        )
    prev_expected = calendar.previous_trading_day(ex_d)
    if prev_expected < calendar.coverage_start:
        return FactorVerificationRecord(
            symbol=display_sym,
            action_type=act.action_type,
            ex_date=ex_d,
            status=FactorVerificationStatus.MISSING_CALENDAR_EVIDENCE,
            expected_factor=_q6(p_mult),
            detail=f"{display_sym} ({ex_d.isoformat()}): calendar does not cover previous trading session {prev_expected.isoformat()}",
        )
    if not ex_bars or ex_bars[0].trade_date != ex_d:
        return FactorVerificationRecord(
            symbol=display_sym,
            action_type=act.action_type,
            ex_date=ex_d,
            status=FactorVerificationStatus.MISSING_EX_DATE_BAR,
            expected_factor=_q6(p_mult),
            detail=f"{display_sym} ({ex_d.isoformat()}): ex-date bar missing; cannot verify {act.action_type.value} factor",
        )
    if not prev_bars or prev_bars[-1].close <= _ZERO:
        return FactorVerificationRecord(
            symbol=display_sym,
            action_type=act.action_type,
            ex_date=ex_d,
            status=FactorVerificationStatus.MISSING_PREV_SESSION_BAR,
            expected_factor=_q6(p_mult),
            detail=f"{display_sym} ({ex_d.isoformat()}): previous-session bar missing; cannot verify {act.action_type.value} factor",
        )
    prev_bar = prev_bars[-1]
    if prev_bar.trade_date != prev_expected:
        return FactorVerificationRecord(
            symbol=display_sym,
            action_type=act.action_type,
            ex_date=ex_d,
            status=FactorVerificationStatus.NON_ADJACENT_PREV_SESSION,
            expected_factor=_q6(p_mult),
            prev_bar_date=prev_bar.trade_date,
            detail=(
                f"{display_sym} ({ex_d.isoformat()}): previous bar {prev_bar.trade_date.isoformat()} != "
                f"expected prior trading session {prev_expected.isoformat()}"
            ),
        )
    obs_ratio = ex_bars[0].open / prev_bar.close
    diff_pct = abs(obs_ratio - p_mult) * _HUNDRED / p_mult
    if diff_pct > factor_tolerance_pct:
        return FactorVerificationRecord(
            symbol=display_sym,
            action_type=act.action_type,
            ex_date=ex_d,
            status=FactorVerificationStatus.FACTOR_MISMATCH,
            expected_factor=_q6(p_mult),
            observed_ratio=_q6(obs_ratio),
            prev_bar_date=prev_bar.trade_date,
            detail=(
                f"{display_sym} ({ex_d.isoformat()}): {act.action_type.value} factor mismatch "
                f"parsed={_q4(p_mult)} vs ex_open/prev_close={_q4(obs_ratio)} "
                f"(diff={_q4(diff_pct)}% > tol={factor_tolerance_pct}%)"
            ),
        )
    return FactorVerificationRecord(
        symbol=display_sym,
        action_type=act.action_type,
        ex_date=ex_d,
        status=FactorVerificationStatus.VERIFIED,
        expected_factor=_q6(p_mult),
        observed_ratio=_q6(obs_ratio),
        prev_bar_date=prev_bar.trade_date,
        detail="",
    )


def adjust_prices_strict(
    raw_bars: Sequence[RawBar],
    actions: Sequence[CorporateActionRecord],
    *,
    identity_links: Sequence[SecurityIdentityLink] = (),
    factor_tolerance_pct: Decimal = Decimal("15.0"),
    include_dividends: bool = False,
    calendar: MarketCalendar | None = None,
) -> PriceAdjustmentResult:
    """Adjust raw bars strictly by ISIN+symbol chain with ex-open/prev-close cross-checking."""
    sym_map, isin_map = build_identity_resolver(identity_links)
    for act in sorted(actions, key=lambda a: a.ex_date or a.record_date or date.min):
        if act.action_type == CorporateActionType.SYMBOL_CHANGE and act.new_symbol:
            old_s = act.symbol.upper()
            new_s = act.new_symbol.upper()
            if old_s != new_s:
                sym_map[old_s] = new_s
        if act.isin and act.new_isin and act.isin.upper() != act.new_isin.upper():
            isin_map[act.isin.upper()] = act.new_isin.upper()

    # Build canonical symbol -> ISIN lookup from bars (preferred, bhavcopy truth) and actions
    # so one-sided ISIN presence (e.g. R1: action has ISIN, legacy bar lacks ISIN) still matches.
    sym_to_bar_isin: dict[str, str] = {}
    for bar in sorted(raw_bars, key=lambda b: (b.trade_date, b.symbol)):
        can_sym = resolve_canonical_symbol(bar.symbol, sym_map)
        can_isin = resolve_canonical_isin(bar.isin, isin_map)
        if can_isin:
            sym_to_bar_isin[can_sym] = can_isin
    sym_to_act_isin: dict[str, str] = {}
    for act in actions:
        can_sym = resolve_canonical_symbol(act.symbol, sym_map)
        can_isin = resolve_canonical_isin(act.isin, isin_map)
        if can_isin and can_sym not in sym_to_bar_isin:
            sym_to_act_isin[can_sym] = can_isin

    # Group bars by canonical identity (preferring canonical ISIN chain, falling back to symbol chain).
    grouped: dict[str, list[tuple[RawBar, str, str]]] = {}
    for bar in sorted(raw_bars, key=lambda b: (b.trade_date, b.symbol)):
        can_sym = resolve_canonical_symbol(bar.symbol, sym_map)
        can_isin = (
            resolve_canonical_isin(bar.isin, isin_map)
            or sym_to_bar_isin.get(can_sym, "")
            or sym_to_act_isin.get(can_sym, "")
        )
        cid = can_isin if can_isin else can_sym
        grouped.setdefault(cid, []).append((bar, can_sym, can_isin))

    actions_by_cid: dict[str, list[CorporateActionRecord]] = {}
    record_date_only_syms: set[str] = set()
    review_items: list[str] = []

    for act in actions:
        can_sym = resolve_canonical_symbol(act.symbol, sym_map)
        can_isin = (
            resolve_canonical_isin(act.isin, isin_map)
            or sym_to_bar_isin.get(can_sym, "")
            or sym_to_act_isin.get(can_sym, "")
        )
        cid = can_isin if can_isin else can_sym
        if act.action_type != CorporateActionType.SYMBOL_CHANGE and act.ex_date is None:
            record_date_only_syms.add(can_sym)
            review_items.append(
                f"{can_sym}: {act.action_type.value} has record_date={act.record_date} but no ex_date"
            )
            continue
        if act.action_type != CorporateActionType.SYMBOL_CHANGE and act.ex_date is not None:
            matched_entries = grouped.get(cid)
            if not matched_entries:
                raise CorporateActionDataError(
                    f"Orphan corporate action for {act.symbol} (ISIN={act.isin or 'none'}) "
                    f"on {act.ex_date.isoformat()}: matches no price bars."
                )
            bar_dates = [e[0].trade_date for e in matched_entries]
            if not (min(bar_dates) <= act.ex_date <= max(bar_dates)):
                raise CorporateActionDataError(
                    f"Orphan corporate action for {act.symbol} (ISIN={act.isin or 'none'}) "
                    f"on {act.ex_date.isoformat()}: outside bar date range "
                    f"{min(bar_dates).isoformat()}..{max(bar_dates).isoformat()}."
                )
        actions_by_cid.setdefault(cid, []).append(act)

    excluded: dict[str, str] = {}
    mismatches: list[str] = []
    verifications: list[FactorVerificationRecord] = []
    adjusted: list[AdjustedBar] = []

    for cid, entries in sorted(grouped.items()):
        entries.sort(key=lambda item: item[0].trade_date)
        bars_only = [e[0] for e in entries]
        display_sym = entries[-1][1]
        p_factors = [_ONE] * len(bars_only)
        v_factors = [_ONE] * len(bars_only)
        sym_actions = sorted(
            actions_by_cid.get(cid, []),
            key=lambda a: a.ex_date or date.min,
            reverse=True,
        )
        sym_failed = False

        for act in sym_actions:
            if act.action_type == CorporateActionType.SYMBOL_CHANGE:
                continue
            if act.action_type == CorporateActionType.DIVIDEND and not include_dividends:
                continue
            ex_d = act.ex_date
            if ex_d is None:  # pragma: no cover — filtered above
                continue

            prev_bars = [b for b in bars_only if b.trade_date < ex_d]
            prev_close = prev_bars[-1].close if prev_bars else None
            ex_bars = [b for b in bars_only if b.trade_date >= ex_d]
            p_mult, v_mult, err = _compute_price_multiplier(act, prev_close)
            if err or p_mult is None:
                excluded[display_sym] = err
                review_items.append(f"{display_sym} ({ex_d.isoformat()}): {err}")
                verifications.append(
                    FactorVerificationRecord(
                        symbol=display_sym,
                        action_type=act.action_type,
                        ex_date=ex_d,
                        status=FactorVerificationStatus.UNKNOWN_FACTOR,
                        detail=err,
                    )
                )
                sym_failed = True
                break

            # Cross-check parsed split/bonus/rights factor strictly using MarketCalendar +
            # adjacent previous-session close and ex-date open (NEVER PrvsClsgPric, F2).
            if act.action_type in {
                CorporateActionType.SPLIT,
                CorporateActionType.BONUS,
                CorporateActionType.RIGHTS,
            }:
                ver = _verify_factor_against_bars(
                    display_sym=display_sym,
                    act=act,
                    ex_d=ex_d,
                    p_mult=p_mult,
                    prev_bars=prev_bars,
                    ex_bars=ex_bars,
                    calendar=calendar,
                    factor_tolerance_pct=factor_tolerance_pct,
                )
                verifications.append(ver)
                if ver.status != FactorVerificationStatus.VERIFIED:
                    excluded[display_sym] = ver.detail
                    review_items.append(ver.detail)
                    if ver.status == FactorVerificationStatus.FACTOR_MISMATCH:
                        mismatches.append(ver.detail)
                    sym_failed = True
                    break

            for idx, bar in enumerate(bars_only):
                if bar.trade_date < ex_d:
                    p_factors[idx] *= p_mult
                    v_factors[idx] *= v_mult

        if sym_failed:
            continue

        for idx, (bar, can_sym, can_isin) in enumerate(entries):
            pf = p_factors[idx]
            vf = v_factors[idx]
            adjusted.append(
                AdjustedBar(
                    trade_date=bar.trade_date,
                    symbol=can_sym,
                    canonical_id=cid,
                    open=_q4(bar.open * pf),
                    high=_q4(bar.high * pf),
                    low=_q4(bar.low * pf),
                    close=_q4(bar.close * pf),
                    volume=int((Decimal(bar.volume) * vf).quantize(_ONE, rounding=ROUND_HALF_UP)),
                    adjustment_factor=_q6(pf),
                    isin=can_isin,
                )
            )

    adjusted.sort(key=lambda b: (b.trade_date, b.symbol))
    method = TOTAL_RETURN_METHOD if include_dividends else DIVIDENDS_EXCLUDED_METHOD
    return PriceAdjustmentResult(
        adjusted_bars=tuple(adjusted),
        excluded_symbols=excluded,
        factor_mismatches=tuple(mismatches),
        record_date_only_symbols=tuple(sorted(record_date_only_syms)),
        review_required=tuple(review_items),
        adjustment_method=method,
        factor_verifications=tuple(verifications),
    )


def detect_unexplained_jumps(
    adjusted_bars: Sequence[AdjustedBar],
    *,
    threshold_pct: Decimal = Decimal("20.0"),
    record_date_only_symbols: Iterable[str] = (),
) -> tuple[tuple[JumpFlag, ...], tuple[str, ...]]:
    """Flag single-day adjusted-price jumps exceeding ``threshold_pct`` for per-symbol lookup."""
    by_sym: dict[str, list[AdjustedBar]] = {}
    for bar in sorted(adjusted_bars, key=lambda b: (b.symbol, b.trade_date)):
        by_sym.setdefault(bar.symbol, []).append(bar)

    flags: list[JumpFlag] = []
    lookup_syms: set[str] = {s.upper() for s in record_date_only_symbols}
    for sym, bars in sorted(by_sym.items()):
        for prev, curr in zip(bars, bars[1:], strict=False):
            if prev.close <= _ZERO:
                continue
            chg = ((curr.close - prev.close) * _HUNDRED / prev.close).quantize(_Q4, rounding=ROUND_HALF_UP)
            if abs(chg) > threshold_pct:
                reason = (
                    "unexplained_jump_with_record_date_only_action"
                    if sym in lookup_syms
                    else "unexplained_jump_exceeds_threshold"
                )
                flags.append(
                    JumpFlag(
                        symbol=sym,
                        trade_date=curr.trade_date,
                        prev_close=prev.close,
                        curr_close=curr.close,
                        change_pct=chg,
                        reason=reason,
                    )
                )
                lookup_syms.add(sym)
    return tuple(flags), tuple(sorted(lookup_syms))


def apply_action_to_position(
    *,
    symbol: str,
    quantity: int,
    avg_cost: Decimal,
    action: CorporateActionRecord,
) -> PositionAdjustment:
    """Apply a verified corporate action to a broker/reconciliation position (never guess)."""
    if quantity == 0:
        return PositionAdjustment(symbol, symbol, 0, _ZERO, False, "zero_quantity")

    if action.action_type == CorporateActionType.SYMBOL_CHANGE:
        if not action.new_symbol:
            raise CorporateActionDataError(f"{symbol}: SYMBOL_CHANGE missing new_symbol")
        return PositionAdjustment(
            symbol=symbol,
            new_symbol=action.new_symbol.upper(),
            quantity=quantity,
            avg_cost=avg_cost,
            applied=True,
            reason="symbol_renamed",
        )

    if action.action_type in {CorporateActionType.SPLIT, CorporateActionType.BONUS}:
        if (
            action.ratio_num is None
            or action.ratio_den is None
            or action.ratio_num <= _ZERO
            or action.ratio_den <= _ZERO
        ):
            raise CorporateActionDataError(
                f"{symbol}: {action.action_type.value} missing valid positive ratio"
            )
        new_qty = int((Decimal(quantity) * action.ratio_num / action.ratio_den).quantize(_ONE, rounding=ROUND_HALF_UP))
        new_avg = (avg_cost * action.ratio_den / action.ratio_num).quantize(_Q4, rounding=ROUND_HALF_UP)
        return PositionAdjustment(
            symbol=symbol,
            new_symbol=symbol,
            quantity=new_qty,
            avg_cost=new_avg,
            applied=True,
            reason=f"{action.action_type.value.lower()}_{action.ratio_num}:{action.ratio_den}",
        )

    raise CorporateActionDataError(
        f"{symbol}: unsupported or unverified position corporate action {action.action_type.value}"
    )
