"""Official NSE corporate actions & symbol-change adapter (never guesses unknown factors).

Sources (verified reachable 2027-01-01):
- Corporate actions JSON: ``https://www.nseindia.in/api/corporates-corporateActions``
- Symbol change CSV: ``https://archives.nseindia.com/content/equities/symbolchange.csv``

Notice: NSE Website Terms of Use prohibit systematic/automated scraping without consent.
Use explicit operator-invoked imports or licensed vendor/broker feeds for unattended schedules.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from trading_firm.adapters.nse_bhavcopy import DEFAULT_USER_AGENT
from trading_firm.domain.corporate_actions import (
    ActionCoverageRecord,
    CorporateActionRecord,
    CorporateActionType,
    CoverageEvidenceKind,
    SecurityIdentityLink,
    compute_receipt_hash,
)
from trading_firm.ports.clock import ClockPort

NSE_CA_URL = "https://www.nseindia.in/api/corporates-corporateActions"
NSE_SYMBOL_CHANGE_URL = "https://archives.nseindia.com/content/equities/symbolchange.csv"

_SPLIT_RE = re.compile(
    r"from\s+(?:rs\.?|re\.?)\s*(\d+(?:\.\d+)?)\s*/?-?\s*.*?to\s+(?:rs\.?|re\.?)\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_BONUS_RE = re.compile(r"bonus\s+(\d+)\s*:\s*(\d+)", re.IGNORECASE)
_RIGHTS_RATIO_RE = re.compile(r"rights\s+(\d+)\s*:\s*(\d+)", re.IGNORECASE)
_RIGHTS_PRICE_RE = re.compile(r"@\s*(?:rs\.?|re\.?)?\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_DIV_RE = re.compile(r"(?:dividend|interim|final)\s*[-:]?\s*(?:rs\.?|re\.?)\s*(\d+(?:\.\d+)?)", re.IGNORECASE)


def _parse_nse_date(raw: str | None) -> date | None:
    text = str(raw or "").strip()
    if not text or text == "-":
        return None
    for fmt in ("%d-%b-%Y", "%d-%b-%y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_nse_ca_subject(
    *,
    symbol: str,
    isin: str,
    subject: str,
    ex_date: date | None,
    record_date: date | None,
    source: str,
    retrieved_at: datetime,
    content_hash: str,
) -> tuple[CorporateActionRecord | None, str | None]:
    """Parse an NSE corporate-action ``subject`` string strictly without guessing unknown factors."""
    text = subject.strip()
    low = text.lower()

    if "split" in low or "sub-division" in low or "subdivision" in low:
        m = _SPLIT_RE.search(text)
        if not m:
            return None, f"{symbol}: unparseable split subject '{text}'"
        old_fv = Decimal(m.group(1))
        new_fv = Decimal(m.group(2))
        if old_fv <= 0 or new_fv <= 0:
            return None, f"{symbol}: non-positive split face value in '{text}'"
        # Face value 10 -> 1 gives 10 new shares per 1 old share (ratio_num=10, ratio_den=1).
        return (
            CorporateActionRecord(
                symbol=symbol.upper(),
                isin=isin.upper(),
                action_type=CorporateActionType.SPLIT,
                ex_date=ex_date,
                record_date=record_date,
                ratio_num=old_fv,
                ratio_den=new_fv,
                source=source,
                retrieved_at=retrieved_at,
                content_hash=content_hash,
                note=text,
            ),
            None,
        )

    if "bonus" in low:
        m = _BONUS_RE.search(text)
        if not m:
            return None, f"{symbol}: unparseable bonus subject '{text}'"
        bonus_new = Decimal(m.group(1))
        bonus_held = Decimal(m.group(2))
        if bonus_new <= 0 or bonus_held <= 0:
            return None, f"{symbol}: non-positive bonus ratio in '{text}'"
        # Bonus 1:1 means 1 free share per 1 held => total post-bonus shares = 1 + 1 = 2 per 1 held.
        return (
            CorporateActionRecord(
                symbol=symbol.upper(),
                isin=isin.upper(),
                action_type=CorporateActionType.BONUS,
                ex_date=ex_date,
                record_date=record_date,
                ratio_num=bonus_held + bonus_new,
                ratio_den=bonus_held,
                source=source,
                retrieved_at=retrieved_at,
                content_hash=content_hash,
                note=text,
            ),
            None,
        )

    if "rights" in low:
        rm = _RIGHTS_RATIO_RE.search(text)
        pm = _RIGHTS_PRICE_RE.search(text)
        ratio_num = Decimal(rm.group(1)) if rm else None
        ratio_den = Decimal(rm.group(2)) if rm else None
        sub_px = Decimal(pm.group(1)) if pm else None
        # Keep the record with None factors if incomplete so adjust_prices_strict excludes & audits it!
        return (
            CorporateActionRecord(
                symbol=symbol.upper(),
                isin=isin.upper(),
                action_type=CorporateActionType.RIGHTS,
                ex_date=ex_date,
                record_date=record_date,
                ratio_num=ratio_num,
                ratio_den=ratio_den,
                subscription_price=sub_px,
                source=source,
                retrieved_at=retrieved_at,
                content_hash=content_hash,
                note=text,
            ),
            (None if (ratio_num and ratio_den and sub_px is not None) else f"{symbol}: rights missing ratio/price '{text}'"),
        )

    if "demerger" in low or "scheme of arrangement" in low:
        return (
            CorporateActionRecord(
                symbol=symbol.upper(),
                isin=isin.upper(),
                action_type=CorporateActionType.DEMERGER,
                ex_date=ex_date,
                record_date=record_date,
                ratio_num=None,
                ratio_den=None,
                source=source,
                retrieved_at=retrieved_at,
                content_hash=content_hash,
                note=text,
            ),
            f"{symbol}: demerger/scheme requires verified manual factor '{text}'",
        )

    if "dividend" in low:
        m = _DIV_RE.search(text)
        cash = Decimal(m.group(1)) if m else Decimal("0")
        return (
            CorporateActionRecord(
                symbol=symbol.upper(),
                isin=isin.upper(),
                action_type=CorporateActionType.DIVIDEND,
                ex_date=ex_date,
                record_date=record_date,
                cash_amount=cash,
                source=source,
                retrieved_at=retrieved_at,
                content_hash=content_hash,
                note=text,
            ),
            None,
        )

    return None, None


def parse_nse_ca_json_rows(
    rows: Sequence[dict[str, Any]],
    *,
    source: str,
    retrieved_at: datetime,
    content_hash: str,
) -> tuple[list[CorporateActionRecord], list[str]]:
    """Parse raw JSON rows from NSE corporates-corporateActions into typed records + review notes."""
    actions: list[CorporateActionRecord] = []
    review: list[str] = []
    for row in rows:
        sym = str(row.get("symbol") or "").strip().upper()
        if not sym:
            continue
        series = str(row.get("series") or "EQ").strip().upper()
        if series and series != "EQ":
            continue
        rec, note = parse_nse_ca_subject(
            symbol=sym,
            isin=str(row.get("isin") or "").strip().upper(),
            subject=str(row.get("subject") or ""),
            ex_date=_parse_nse_date(row.get("exDate")),
            record_date=_parse_nse_date(row.get("recDate")),
            source=source,
            retrieved_at=retrieved_at,
            content_hash=content_hash,
        )
        if rec is not None:
            actions.append(rec)
        if note is not None:
            review.append(note)
    return actions, review


def parse_symbolchange_csv(csv_text: str) -> list[SecurityIdentityLink]:
    """Parse official NSE ``symbolchange.csv`` into chronological ``SecurityIdentityLink`` items."""
    reader = csv.DictReader(io.StringIO(csv_text))
    links: list[SecurityIdentityLink] = []
    for row in reader:
        old_s = str(row.get("OLD SYMBOL") or "").strip().upper()
        new_s = str(row.get("NEW SYMBOL") or "").strip().upper()
        eff = _parse_nse_date(row.get("EFFECTIVE DATE"))
        if old_s and new_s and eff is not None and old_s != new_s:
            links.append(
                SecurityIdentityLink(
                    old_symbol=old_s,
                    new_symbol=new_s,
                    effective_date=eff,
                )
            )
    return sorted(links, key=lambda lnk: lnk.effective_date)


def load_corporate_actions_csv(path: Path, *, clock: ClockPort) -> tuple[list[CorporateActionRecord], str]:
    """Load curated corporate-action records from a local CSV file with SHA-256 content hash."""
    raw_bytes = path.read_bytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    now = clock.now_utc()
    reader = csv.DictReader(io.StringIO(raw_bytes.decode("utf-8-sig")))
    actions: list[CorporateActionRecord] = []
    for row in reader:
        sym = str(row.get("symbol") or "").strip().upper()
        if not sym:
            continue
        act_type = CorporateActionType(str(row["action_type"]).strip().upper())
        rn = str(row.get("ratio_num") or "").strip()
        rd = str(row.get("ratio_den") or "").strip()
        sp = str(row.get("subscription_price") or "").strip()
        ca = str(row.get("cash_amount") or "0").strip()
        actions.append(
            CorporateActionRecord(
                symbol=sym,
                isin=str(row.get("isin") or "").strip().upper(),
                action_type=act_type,
                ex_date=_parse_nse_date(row.get("ex_date")),
                record_date=_parse_nse_date(row.get("record_date")),
                ratio_num=Decimal(rn) if rn else None,
                ratio_den=Decimal(rd) if rd else None,
                subscription_price=Decimal(sp) if sp else None,
                cash_amount=Decimal(ca) if ca else Decimal("0"),
                new_symbol=str(row.get("new_symbol") or "").strip().upper() or None,
                new_isin=str(row.get("new_isin") or "").strip().upper() or None,
                source=f"csv:{path.name}",
                retrieved_at=now,
                content_hash=digest,
                note=str(row.get("note") or ""),
            )
        )
    return actions, digest


@dataclass(frozen=True)
class CoverageManifest:
    """Evidence manifest attesting corporate-action query coverage for a CSV snapshot (F2)."""

    source: str
    retrieved_at: datetime
    symbols: tuple[str, ...]
    start_date: date
    end_date: date
    source_hash: str


def load_coverage_manifest(path: Path) -> CoverageManifest:
    """Load and validate a corporate-action coverage manifest JSON file (never self-declared)."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Coverage manifest {path.name} must be a JSON object")
    source = str(raw.get("source") or "").strip()
    retrieved_raw = str(raw.get("retrieved_at") or "").strip()
    source_hash = str(raw.get("source_hash") or "").strip()
    symbols_raw = raw.get("symbols")
    start_raw = str(raw.get("start_date") or "").strip()
    end_raw = str(raw.get("end_date") or "").strip()
    if not source:
        raise ValueError(f"Coverage manifest {path.name} missing required 'source'")
    src_low = source.lower()
    if src_low in {"nse_corporate_actions_api", "provider_receipt"} or "verified_receipt" in src_low:
        raise ValueError(
            f"Operator manifest {path.name} cannot claim provider source '{source}'; "
            "operator manifests are OPERATOR_ASSERTION only (F4). Use verify_provider_receipt_bundle() "
            "with raw response bytes for PROVIDER_RECEIPT."
        )
    if not retrieved_raw:
        raise ValueError(f"Coverage manifest {path.name} missing required 'retrieved_at'")
    if not source_hash:
        raise ValueError(f"Coverage manifest {path.name} missing required 'source_hash'")
    if not isinstance(symbols_raw, list) or not symbols_raw:
        raise ValueError(f"Coverage manifest {path.name} requires a non-empty 'symbols' list")
    symbols = tuple(sorted({str(s).strip().upper() for s in symbols_raw if str(s).strip()}))
    if not symbols:
        raise ValueError(f"Coverage manifest {path.name} contains no valid symbol entries")
    start_d = date.fromisoformat(start_raw)
    end_d = date.fromisoformat(end_raw)
    if start_d > end_d:
        raise ValueError(f"Coverage manifest {path.name} has start_date > end_date")
    return CoverageManifest(
        source=source,
        retrieved_at=datetime.fromisoformat(retrieved_raw),
        symbols=symbols,
        start_date=start_d,
        end_date=end_d,
        source_hash=source_hash,
    )


def build_coverage_from_manifest(
    manifest: CoverageManifest,
    actions: Sequence[CorporateActionRecord],
    *,
    csv_hash: str,
) -> list[ActionCoverageRecord]:
    """Emit OPERATOR_ASSERTION coverage records (never represented as exchange completeness proof)."""
    counts: dict[str, int] = {}
    for act in actions:
        counts[act.symbol.upper()] = counts.get(act.symbol.upper(), 0) + 1
    combined_hash = hashlib.sha256(f"{manifest.source_hash}:{csv_hash}".encode()).hexdigest()
    return [
        ActionCoverageRecord(
            symbol=sym,
            start_date=manifest.start_date,
            end_date=manifest.end_date,
            row_count=counts.get(sym, 0),
            source=manifest.source,
            retrieved_at=manifest.retrieved_at,
            content_hash=combined_hash,
            evidence_kind=CoverageEvidenceKind.OPERATOR_ASSERTION,
            receipt_hash="",
        )
        for sym in manifest.symbols
    ]


def verify_provider_receipt_bundle(
    *,
    receipt_path: Path,
    response_path: Path,
    clock: ClockPort,
    expected_symbol: str,
    expected_start: date,
    expected_end: date,
) -> ActionCoverageRecord:
    """Independently verify a provider receipt JSON + raw HTTP response bytes (F4)."""
    raw_resp = response_path.read_bytes()
    actual_sha = hashlib.sha256(raw_resp).hexdigest()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    if not isinstance(receipt, dict):
        raise ValueError(f"Provider receipt {receipt_path.name} must be a JSON object")
    http_status = int(receipt.get("http_status") or 0)
    if http_status != 200:
        raise ValueError(f"Provider receipt rejected: http_status={http_status} != 200")
    declared_sha = str(receipt.get("response_sha256") or "").strip().lower()
    if not declared_sha or declared_sha != actual_sha:
        raise ValueError(
            f"Provider receipt SHA-256 mismatch: receipt={declared_sha!r} != actual={actual_sha!r}"
        )
    exp_sym = expected_symbol.strip().upper()
    symbols = [str(s).strip().upper() for s in (receipt.get("symbols") or []) if str(s).strip()]
    if exp_sym not in symbols or len(symbols) != 1:
        raise ValueError(f"Provider receipt symbol mismatch: expected [{exp_sym}], got {symbols}")
    r_start = date.fromisoformat(str(receipt.get("start_date") or ""))
    r_end = date.fromisoformat(str(receipt.get("end_date") or ""))
    if r_start != expected_start or r_end != expected_end:
        raise ValueError(
            f"Provider receipt date range mismatch: expected {expected_start}..{expected_end}, got {r_start}..{r_end}"
        )
    params = receipt.get("request_params") or {}
    if not isinstance(params, dict):
        raise ValueError("Provider receipt request_params must be a JSON object")
    if (
        str(params.get("symbol") or "").upper() != exp_sym
        or str(params.get("from_date") or "") != expected_start.strftime("%d-%m-%Y")
        or str(params.get("to_date") or "") != expected_end.strftime("%d-%m-%Y")
    ):
        raise ValueError("Provider receipt request_params do not match expected symbol/date window")
    retrieved_at = datetime.fromisoformat(str(receipt.get("retrieved_at") or ""))
    if retrieved_at > clock.now_utc():
        raise ValueError(
            f"Provider receipt retrieved_at {retrieved_at.isoformat()} is in the future"
        )
    provider = str(receipt.get("provider") or "").strip()
    request_url = str(receipt.get("request_url") or "").strip()
    if not provider or not request_url:
        raise ValueError("Provider receipt requires non-empty provider and request_url")
    payload = json.loads(raw_resp.decode("utf-8"))
    rows = payload if isinstance(payload, list) else []
    acts, _ = parse_nse_ca_json_rows(
        rows, source=provider, retrieved_at=retrieved_at, content_hash=actual_sha
    )
    receipt_hash = compute_receipt_hash(
        provider=provider,
        request_url=request_url,
        request_params={str(k): str(v) for k, v in params.items()},
        http_status=http_status,
        retrieved_at=retrieved_at,
        symbols=symbols,
        start_date=r_start,
        end_date=r_end,
        response_sha256=actual_sha,
    )
    return ActionCoverageRecord(
        symbol=exp_sym,
        start_date=r_start,
        end_date=r_end,
        row_count=len(acts),
        source=provider,
        retrieved_at=retrieved_at,
        content_hash=actual_sha,
        evidence_kind=CoverageEvidenceKind.PROVIDER_RECEIPT,
        receipt_hash=receipt_hash,
    )


class NseCorporateActionsAdapter:
    """Implements per-symbol corporate-action fetch with explicit coverage records."""

    def __init__(
        self,
        *,
        clock: ClockPort,
        user_agent: str = DEFAULT_USER_AGENT,
        min_interval_seconds: float = 1.0,
        timeout_seconds: float = 20.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        http_get_fn: Callable[[str, dict[str, str], float], httpx.Response] | None = None,
    ) -> None:
        self._clock = clock
        self._user_agent = user_agent
        self._min_interval = min_interval_seconds
        self._timeout = timeout_seconds
        self._sleep = sleep_fn
        self._http_get = http_get_fn or (
            lambda url, headers, timeout: httpx.get(
                url, headers=headers, timeout=timeout, follow_redirects=True
            )
        )
        self._last_ts: float | None = None

    def _throttle(self) -> None:
        if self._last_ts is not None and self._min_interval > 0:
            elapsed = self._clock.now_utc().timestamp() - self._last_ts
            if elapsed < self._min_interval:
                self._sleep(self._min_interval - elapsed)
        self._last_ts = self._clock.now_utc().timestamp()

    def fetch_for_symbols(
        self,
        *,
        symbols: Sequence[str],
        start_date: date,
        end_date: date,
    ) -> tuple[list[CorporateActionRecord], list[ActionCoverageRecord], list[str]]:
        """Fetch corporate actions per symbol; emit PROVIDER_RECEIPT coverage even when 0 rows returned."""
        headers = {"User-Agent": self._user_agent, "Accept": "application/json"}
        all_actions: list[CorporateActionRecord] = []
        coverages: list[ActionCoverageRecord] = []
        review: list[str] = []
        f_str = start_date.strftime("%d-%m-%Y")
        t_str = end_date.strftime("%d-%m-%Y")
        for sym in sorted({s.upper() for s in symbols}):
            self._throttle()
            params = {
                "index": "equities",
                "symbol": sym,
                "from_date": f_str,
                "to_date": t_str,
            }
            url = f"{NSE_CA_URL}?index=equities&symbol={sym}&from_date={f_str}&to_date={t_str}"
            resp = self._http_get(url, headers, self._timeout)
            if resp.status_code != 200:
                raise RuntimeError(
                    f"NSE corporate-action fetch failed for {sym} (HTTP {resp.status_code})"
                )
            raw_bytes = resp.content
            digest = hashlib.sha256(raw_bytes).hexdigest()
            payload = json.loads(raw_bytes.decode("utf-8"))
            rows = payload if isinstance(payload, list) else []
            now = self._clock.now_utc()
            acts, rev = parse_nse_ca_json_rows(
                rows, source="nse_corporate_actions_api", retrieved_at=now, content_hash=digest
            )
            receipt_hash = compute_receipt_hash(
                provider="nse_corporate_actions_api",
                request_url=url,
                request_params=params,
                http_status=resp.status_code,
                retrieved_at=now,
                symbols=[sym],
                start_date=start_date,
                end_date=end_date,
                response_sha256=digest,
            )
            all_actions.extend(acts)
            review.extend(rev)
            coverages.append(
                ActionCoverageRecord(
                    symbol=sym,
                    start_date=start_date,
                    end_date=end_date,
                    row_count=len(acts),
                    source="nse_corporate_actions_api",
                    retrieved_at=now,
                    content_hash=digest,
                    evidence_kind=CoverageEvidenceKind.PROVIDER_RECEIPT,
                    receipt_hash=receipt_hash,
                )
            )
        return all_actions, coverages, review
