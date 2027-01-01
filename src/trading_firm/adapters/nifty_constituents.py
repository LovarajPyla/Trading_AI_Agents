"""Reviewed, content-hashed point-in-time NIFTY 100 membership CSV adapter (Slice 6).

Each interval records ``symbol,start_date,end_date,sector,isin,source_pdf_hash,reviewed_by``.
Current snapshots (``ind_nifty100list.csv``) are strictly used for *today* verification only,
never backfilled as historical membership.
"""

from __future__ import annotations

import csv
import hashlib
import io
from datetime import date
from pathlib import Path

from trading_firm.domain.membership import VerifiedConstituentInterval


def load_verified_membership_csv(
    path: Path,
    *,
    require_pdf_hash: bool = True,
) -> tuple[list[VerifiedConstituentInterval], str]:
    """Load reviewed PIT membership intervals and return ``(intervals, sha256_file_hash)``."""
    raw_bytes = path.read_bytes()
    file_hash = hashlib.sha256(raw_bytes).hexdigest()
    reader = csv.DictReader(io.StringIO(raw_bytes.decode("utf-8-sig")))
    intervals: list[VerifiedConstituentInterval] = []
    for row in reader:
        sym = str(row.get("symbol") or "").strip().upper()
        if not sym:
            continue
        pdf_hash = str(row.get("source_pdf_hash") or "").strip()
        if require_pdf_hash and not pdf_hash:
            raise ValueError(
                f"Membership row for '{sym}' in {path.name} is missing required source_pdf_hash"
            )
        intervals.append(
            VerifiedConstituentInterval(
                symbol=sym,
                start_date=date.fromisoformat(str(row["start_date"]).strip()),
                end_date=date.fromisoformat(str(row["end_date"]).strip()),
                sector=str(row.get("sector") or "Unknown").strip(),
                isin=str(row.get("isin") or "").strip().upper(),
                source_pdf_hash=pdf_hash,
                reviewed_by=str(row.get("reviewed_by") or "").strip(),
            )
        )
    if not intervals:
        raise ValueError(f"Membership CSV {path} contains no constituent intervals")
    return intervals, file_hash


def parse_delisted_csv(csv_text: str) -> dict[str, date]:
    """Parse official NSE ``delisted.csv`` into ``{symbol: delisted_date}`` for gap accounting."""
    from datetime import datetime

    reader = csv.DictReader(io.StringIO(csv_text))
    result: dict[str, date] = {}
    for row in reader:
        sym = str(row.get("Symbol") or "").strip().upper()
        raw_dt = str(row.get("Delisted Date") or "").strip()
        if not sym or not raw_dt:
            continue
        for fmt in ("%d-%b-%y", "%d-%b-%Y", "%Y-%m-%d"):
            try:
                result[sym] = datetime.strptime(raw_dt, fmt).date()
                break
            except ValueError:
                continue
    return result


def parse_current_nifty100_symbols(csv_text: str) -> frozenset[str]:
    """Parse ``ind_nifty100list.csv`` strictly for verifying *current-date* constituents."""
    reader = csv.DictReader(io.StringIO(csv_text))
    return frozenset(
        str(row.get("Symbol") or "").strip().upper()
        for row in reader
        if str(row.get("Symbol") or "").strip()
    )
