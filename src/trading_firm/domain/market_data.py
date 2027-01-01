"""Pure-stdlib market data provenance, corporate actions, survivorship, and quality gates (B3).

Zero third-party imports, zero I/O, zero wall-clock calls, Decimal everywhere for prices/ratios.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from trading_firm.domain.calendar import MarketCalendar
from trading_firm.domain.corporate_actions import CorporateActionType

_Q4 = Decimal("0.0001")
_Q2 = Decimal("0.01")
_ZERO = Decimal("0")
_ONE = Decimal("1")
_HUNDRED = Decimal("100")

HONEST_BACKTEST_LIMITATIONS: tuple[str, ...] = (
    "Historical performance does not predict future returns.",
    "Free public market data may contain vendor errors, missing sessions, or revision lag.",
    "Corporate-action adjustment methodologies differ across data vendors.",
    "Survivorship gaps exist wherever delisted constituent histories are unavailable.",
    "Backtest fills model statutory costs and fixed slippage assumptions, not full order-book queue priority.",
)


class SyntheticDataRefusedError(PermissionError):
    """Raised when a synthetic dataset enters any production backtest or order-decision path."""


class UnofficialPrimarySourceError(PermissionError):
    """Raised when an unofficial source (such as Yahoo Finance) is configured as primary data."""


class CrossValidationMismatchError(ValueError):
    """Raised when primary and secondary price sources diverge beyond configured tolerance."""


@dataclass(frozen=True)
class DataProvenance:
    """Immutable provenance attached to every market dataset loaded into the firm."""

    source_name: str
    source_url: str
    retrieved_at: datetime
    adjustment_method: str
    license_note: str
    content_hash: str
    is_official: bool
    is_synthetic: bool
    close_methodology_notes: tuple[str, ...] = ()


def ensure_non_synthetic(provenance: DataProvenance | None, *, context: str) -> None:
    """Fail closed if provenance is missing or indicates synthetic/fake data in a decision path."""
    if provenance is None:
        raise SyntheticDataRefusedError(
            f"Refusing {context}: dataset has no provenance metadata (real data provenance required)."
        )
    if provenance.is_synthetic or "synthetic" in provenance.source_name.lower():
        raise SyntheticDataRefusedError(
            f"Refusing {context}: synthetic dataset '{provenance.source_name}' is strictly "
            f"forbidden in production backtest and order-decision paths (B3)."
        )


def enforce_non_unofficial_primary(provenance: DataProvenance, *, context: str) -> None:
    """Prevent unofficial sources (e.g. Yahoo Finance) from acting as primary decision data."""
    if not provenance.is_official or "yahoo" in provenance.source_name.lower():
        raise UnofficialPrimarySourceError(
            f"Refusing {context}: '{provenance.source_name}' is unofficial and may be used "
            f"only as a secondary cross-check, never as primary market data."
        )


__all__ = ["CorporateActionType"]


@dataclass(frozen=True)
class OhlcvBar:
    """Exact Decimal OHLCV bar for a single symbol and trading date."""

    trade_date: date
    symbol: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    isin: str = ""


@dataclass(frozen=True)
class CorporateAction:
    """Single corporate action event affecting historical price/volume continuity or symbol name."""

    symbol: str
    ex_date: date
    action_type: CorporateActionType
    ratio_num: Decimal = _ONE
    ratio_den: Decimal = _ONE
    cash_amount: Decimal = _ZERO
    new_symbol: str | None = None
    note: str = ""


def _q_price(val: Decimal) -> Decimal:
    return val.quantize(_Q4, rounding=ROUND_HALF_UP)


def apply_corporate_actions(
    raw_bars: Sequence[OhlcvBar],
    actions: Sequence[CorporateAction],
) -> list[OhlcvBar]:
    """Build backward-adjusted OHLCV series from raw bars and corporate actions.

    - ``SPLIT`` / ``BONUS``: ``ratio_num`` post-event shares per ``ratio_den`` pre-event shares
      (e.g. 2:1 split or 1:1 bonus => ``ratio_num=2, ratio_den=1``). Prices before ``ex_date``
      are multiplied by ``ratio_den / ratio_num``; volumes multiplied by ``ratio_num / ratio_den``.
    - ``DIVIDEND``: cash dividend ``cash_amount`` adjusts pre-``ex_date`` prices by
      ``(prev_close - cash_amount) / prev_close`` using the last raw close strictly before ``ex_date``.
    - ``SYMBOL_CHANGE``: remaps ``symbol`` to ``new_symbol`` on dates before ``ex_date`` so the
      adjusted series shares one continuous ticker (raw bars remain unmodified).
    """
    sorted_bars = sorted(raw_bars, key=lambda b: (b.symbol, b.trade_date))
    by_symbol: dict[str, list[OhlcvBar]] = {}
    for b in sorted_bars:
        by_symbol.setdefault(b.symbol, []).append(b)

    rename_map: dict[str, str] = {}
    for act in sorted(actions, key=lambda a: a.ex_date):
        if act.action_type == CorporateActionType.SYMBOL_CHANGE and act.new_symbol:
            rename_map[act.symbol] = act.new_symbol

    actions_by_sym: dict[str, list[CorporateAction]] = {}
    for act in sorted(actions, key=lambda a: a.ex_date, reverse=True):
        actions_by_sym.setdefault(act.symbol, []).append(act)

    adjusted: list[OhlcvBar] = []
    for sym, sym_bars in sorted(by_symbol.items()):
        sym_actions = actions_by_sym.get(sym, [])
        price_factors = [_ONE] * len(sym_bars)
        vol_factors = [_ONE] * len(sym_bars)

        for act in sym_actions:
            if act.action_type in {CorporateActionType.SPLIT, CorporateActionType.BONUS}:
                if act.ratio_num <= _ZERO or act.ratio_den <= _ZERO:
                    raise ValueError(f"Corporate action {act.symbol} {act.ex_date} has non-positive ratio")
                p_mult = act.ratio_den / act.ratio_num
                v_mult = act.ratio_num / act.ratio_den
                for idx, bar in enumerate(sym_bars):
                    if bar.trade_date < act.ex_date:
                        price_factors[idx] *= p_mult
                        vol_factors[idx] *= v_mult
            elif act.action_type == CorporateActionType.DIVIDEND and act.cash_amount > _ZERO:
                prev_closes = [b.close for b in sym_bars if b.trade_date < act.ex_date]
                if prev_closes and prev_closes[-1] > act.cash_amount:
                    p_mult = (prev_closes[-1] - act.cash_amount) / prev_closes[-1]
                    for idx, bar in enumerate(sym_bars):
                        if bar.trade_date < act.ex_date:
                            price_factors[idx] *= p_mult

        target_sym = rename_map.get(sym, sym)
        for idx, bar in enumerate(sym_bars):
            pf = price_factors[idx]
            vf = vol_factors[idx]
            adjusted.append(
                OhlcvBar(
                    trade_date=bar.trade_date,
                    symbol=target_sym,
                    open=_q_price(bar.open * pf),
                    high=_q_price(bar.high * pf),
                    low=_q_price(bar.low * pf),
                    close=_q_price(bar.close * pf),
                    volume=int((Decimal(bar.volume) * vf).quantize(_ONE, rounding=ROUND_HALF_UP)),
                )
            )
    return sorted(adjusted, key=lambda b: (b.trade_date, b.symbol))


@dataclass(frozen=True)
class ConstituentInterval:
    """Point-in-time index membership interval [start_date, end_date] inclusive."""

    symbol: str
    start_date: date
    end_date: date
    sector: str = "Unknown"


@dataclass(frozen=True)
class SurvivorshipReport:
    """Quantifies missing constituent-days so survivorship bias is NEVER hidden."""

    expected_constituent_days: int
    missing_constituent_days: int
    missing_pct: Decimal
    missing_symbols: tuple[str, ...]
    warning: str


def compute_survivorship_report(
    intervals: Sequence[ConstituentInterval],
    available_symbol_dates: Iterable[tuple[str, date]],
    trading_days: Sequence[date],
) -> SurvivorshipReport:
    available = set(available_symbol_dates)
    expected = 0
    missing = 0
    missing_syms: set[str] = set()
    for iv in intervals:
        for d in trading_days:
            if iv.start_date <= d <= iv.end_date:
                expected += 1
                if (iv.symbol, d) not in available:
                    missing += 1
                    missing_syms.add(iv.symbol)
    pct = (
        (Decimal(missing) * _HUNDRED / Decimal(expected)).quantize(_Q2, rounding=ROUND_HALF_UP)
        if expected > 0
        else _ZERO
    )
    warning = (
        f"SURVIVORSHIP-BIAS WARNING: {pct}% of constituent-days missing "
        f"({missing}/{expected}) across {len(missing_syms)} symbol(s)."
        if missing > 0
        else "No constituent-day gaps detected across requested trading sessions."
    )
    return SurvivorshipReport(
        expected_constituent_days=expected,
        missing_constituent_days=missing,
        missing_pct=pct,
        missing_symbols=tuple(sorted(missing_syms)),
        warning=warning,
    )


@dataclass(frozen=True)
class DataQualityReport:
    dataset_hash: str
    total_rows: int
    duplicate_rows: int
    non_positive_price_rows: int
    outlier_return_rows: int
    missing_calendar_days: int
    volume_anomalies: int
    passed: bool
    warnings: tuple[str, ...]
    limitations: tuple[str, ...]


def compute_bars_hash(bars: Sequence[OhlcvBar]) -> str:
    payload = [
        [
            b.trade_date.isoformat(),
            b.symbol,
            b.isin,
            str(b.open),
            str(b.high),
            str(b.low),
            str(b.close),
            b.volume,
        ]
        for b in sorted(bars, key=lambda x: (x.trade_date, x.symbol))
    ]
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def run_data_quality_gates(
    bars: Sequence[OhlcvBar],
    calendar: MarketCalendar | None = None,
    *,
    outlier_return_threshold_pct: Decimal = Decimal("25.0"),
) -> DataQualityReport:
    """Validate OHLCV dataset quality; flag outliers without silently deleting rows."""
    seen: set[tuple[str, date]] = set()
    dupes = 0
    non_pos = 0
    vol_anom = 0
    outliers = 0
    by_sym: dict[str, list[OhlcvBar]] = {}
    dates_present: set[date] = set()

    for b in sorted(bars, key=lambda x: (x.symbol, x.trade_date)):
        key = (b.symbol, b.trade_date)
        if key in seen:
            dupes += 1
        seen.add(key)
        dates_present.add(b.trade_date)
        if b.open <= _ZERO or b.high <= _ZERO or b.low <= _ZERO or b.close <= _ZERO:
            non_pos += 1
        if b.volume <= 0:
            vol_anom += 1
        by_sym.setdefault(b.symbol, []).append(b)

    for sym_bars in by_sym.values():
        for prev, curr in zip(sym_bars, sym_bars[1:], strict=False):
            if prev.close > _ZERO:
                ret_pct = abs((curr.close - prev.close) * _HUNDRED / prev.close)
                if ret_pct > outlier_return_threshold_pct:
                    outliers += 1

    missing_days = 0
    if calendar is not None and dates_present:
        d_cur = min(dates_present)
        d_end = max(dates_present)
        while d_cur <= d_end:
            if calendar.is_trading_day(d_cur) and d_cur not in dates_present:
                missing_days += 1
            d_cur += timedelta(days=1)

    warnings: list[str] = []
    if outliers > 0:
        warnings.append(
            f"{outliers} outlier daily return(s) > {outlier_return_threshold_pct}% flagged (retained, not deleted)."
        )
    if vol_anom > 0:
        warnings.append(f"{vol_anom} zero/negative volume row(s) flagged.")
    if missing_days > 0:
        warnings.append(f"{missing_days} trading day(s) missing relative to market calendar.")

    passed = dupes == 0 and non_pos == 0
    return DataQualityReport(
        dataset_hash=compute_bars_hash(bars),
        total_rows=len(bars),
        duplicate_rows=dupes,
        non_positive_price_rows=non_pos,
        outlier_return_rows=outliers,
        missing_calendar_days=missing_days,
        volume_anomalies=vol_anom,
        passed=passed,
        warnings=tuple(warnings),
        limitations=HONEST_BACKTEST_LIMITATIONS,
    )


@dataclass(frozen=True)
class CrossValidationReport:
    compared_rows: int
    mismatched_rows: int
    max_diff_pct: Decimal
    tolerance_pct: Decimal
    passed: bool


def cross_validate_price_sources(
    primary: Sequence[OhlcvBar],
    secondary: Sequence[OhlcvBar],
    *,
    tolerance_pct: Decimal = Decimal("0.5"),
    fail_on_mismatch: bool = True,
) -> CrossValidationReport:
    """Compare overlapping (symbol, trade_date) closes across two independent sources."""
    p_map = {(b.symbol, b.trade_date): b.close for b in primary}
    s_map = {(b.symbol, b.trade_date): b.close for b in secondary}
    overlap = sorted(set(p_map) & set(s_map))
    mismatches = 0
    max_diff = _ZERO
    for key in overlap:
        pc = p_map[key]
        sc = s_map[key]
        if pc <= _ZERO:
            continue
        diff_pct = (abs(pc - sc) * _HUNDRED / pc).quantize(_Q4, rounding=ROUND_HALF_UP)
        if diff_pct > max_diff:
            max_diff = diff_pct
        if diff_pct > tolerance_pct:
            mismatches += 1
    passed = mismatches == 0
    report = CrossValidationReport(
        compared_rows=len(overlap),
        mismatched_rows=mismatches,
        max_diff_pct=max_diff,
        tolerance_pct=tolerance_pct,
        passed=passed,
    )
    if fail_on_mismatch and not passed:
        raise CrossValidationMismatchError(
            f"Source cross-validation failed: {mismatches}/{len(overlap)} rows exceeded "
            f"{tolerance_pct}% tolerance (max diff {max_diff}%)."
        )
    return report
