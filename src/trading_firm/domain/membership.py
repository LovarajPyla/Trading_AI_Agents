"""Pure-stdlib point-in-time index membership coverage, identity merging, and survivorship limits.

Zero third-party imports, zero I/O, zero wall-clock calls.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from trading_firm.domain.corporate_actions import (
    SecurityIdentityLink,
    build_identity_resolver,
    resolve_canonical_symbol,
)
from trading_firm.domain.market_data import SurvivorshipReport


class MembershipCoverageError(ValueError):
    """Raised when point-in-time index membership is empty, inverted, or incomplete."""


class SurvivorshipLimitExceededError(ValueError):
    """Raised when missing constituent-days exceed the configured maximum survivorship threshold."""


@dataclass(frozen=True)
class VerifiedConstituentInterval:
    """Reviewed PIT membership interval carrying optional source PDF hash and reviewer metadata."""

    symbol: str
    start_date: date
    end_date: date
    sector: str = "Unknown"
    isin: str = ""
    source_pdf_hash: str = ""
    reviewed_by: str = ""


def merge_identity_intervals(
    intervals: Sequence[VerifiedConstituentInterval],
    identity_links: Sequence[SecurityIdentityLink],
) -> tuple[VerifiedConstituentInterval, ...]:
    """Map renamed symbols to canonical tickers and coalesce adjacent/overlapping intervals."""
    sym_map, _ = build_identity_resolver(identity_links)
    grouped: dict[str, list[VerifiedConstituentInterval]] = {}
    for iv in intervals:
        can_sym = resolve_canonical_symbol(iv.symbol, sym_map)
        grouped.setdefault(can_sym, []).append(
            VerifiedConstituentInterval(
                symbol=can_sym,
                start_date=iv.start_date,
                end_date=iv.end_date,
                sector=iv.sector,
                isin=iv.isin,
                source_pdf_hash=iv.source_pdf_hash,
                reviewed_by=iv.reviewed_by,
            )
        )

    merged: list[VerifiedConstituentInterval] = []
    for can_sym, items in sorted(grouped.items()):
        items.sort(key=lambda x: (x.start_date, x.end_date))
        cur = items[0]
        for nxt in items[1:]:
            if nxt.start_date <= cur.end_date + timedelta(days=1):
                cur = VerifiedConstituentInterval(
                    symbol=can_sym,
                    start_date=cur.start_date,
                    end_date=max(cur.end_date, nxt.end_date),
                    sector=nxt.sector or cur.sector,
                    isin=nxt.isin or cur.isin,
                    source_pdf_hash=nxt.source_pdf_hash or cur.source_pdf_hash,
                    reviewed_by=nxt.reviewed_by or cur.reviewed_by,
                )
            else:
                merged.append(cur)
                cur = nxt
        merged.append(cur)
    return tuple(merged)


def validate_membership_coverage(
    intervals: Sequence[VerifiedConstituentInterval],
    start_date: date,
    end_date: date,
    *,
    require_pdf_hash: bool = False,
) -> tuple[date, date]:
    """Fail closed if PIT membership is empty, inverted, missing PDF hashes, or has date gaps."""
    if not intervals:
        raise MembershipCoverageError(
            "Point-in-time index membership is empty; refusing silent fallback to all symbols (P2)."
        )
    if end_date < start_date:
        raise MembershipCoverageError(
            f"Invalid coverage range: end_date {end_date.isoformat()} < start_date {start_date.isoformat()}"
        )

    for iv in intervals:
        if iv.end_date < iv.start_date:
            raise MembershipCoverageError(
                f"Membership interval for '{iv.symbol}' is inverted: "
                f"{iv.start_date.isoformat()} > {iv.end_date.isoformat()}"
            )
        if require_pdf_hash and not iv.source_pdf_hash.strip():
            raise MembershipCoverageError(
                f"Membership interval for '{iv.symbol}' ({iv.start_date.isoformat()}.."
                f"{iv.end_date.isoformat()}) is missing source_pdf_hash provenance."
            )

    spans = sorted((iv.start_date, iv.end_date) for iv in intervals)
    cov_start = spans[0][0]
    cov_end = max(s[1] for s in spans)

    # Check continuous daily coverage across [start_date, end_date].
    relevant = [(s, e) for s, e in spans if e >= start_date and s <= end_date]
    if not relevant or relevant[0][0] > start_date:
        raise MembershipCoverageError(
            f"Membership does not cover requested start_date {start_date.isoformat()} "
            f"(available starts {cov_start.isoformat()})."
        )
    cur_end = relevant[0][1]
    for s, e in relevant[1:]:
        if s > cur_end + timedelta(days=1):
            raise MembershipCoverageError(
                f"Membership gap detected between {(cur_end + timedelta(days=1)).isoformat()} "
                f"and {(s - timedelta(days=1)).isoformat()}."
            )
        if e > cur_end:
            cur_end = e
    if cur_end < end_date:
        raise MembershipCoverageError(
            f"Membership does not cover requested end_date {end_date.isoformat()} "
            f"(available ends {cur_end.isoformat()})."
        )
    return cov_start, cov_end


def assert_survivorship_within_limit(
    report: SurvivorshipReport,
    *,
    max_missing_pct: Decimal = Decimal("2.0"),
) -> str:
    """Warn above 0% missing constituent-days; fail closed above ``max_missing_pct``."""
    if report.missing_pct > max_missing_pct:
        raise SurvivorshipLimitExceededError(
            f"Survivorship gap {report.missing_pct}% exceeds max allowed {max_missing_pct}% "
            f"({report.missing_constituent_days}/{report.expected_constituent_days} missing "
            f"across {len(report.missing_symbols)} symbol(s))."
        )
    return report.warning
