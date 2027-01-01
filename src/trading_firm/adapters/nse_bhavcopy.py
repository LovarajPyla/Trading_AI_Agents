"""Official NSE UDiFF EOD bhavcopy adapter + unofficial Yahoo Finance cross-check adapter (B3).

Respects exchange terms and rate limits:
- Descriptive User-Agent
- Polite throttling (``min_interval_seconds``)
- Exponential backoff retry on transient errors
- Local raw-ZIP archive cache keyed by date
- Immutable SHA-256 content hash & DataProvenance attached to every fetch
"""

from __future__ import annotations

import csv
import hashlib
import io
import time
import zipfile
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from trading_firm.domain.market_data import (
    DataProvenance,
    OhlcvBar,
    compute_bars_hash,
)
from trading_firm.ports.clock import ClockPort

DEFAULT_USER_AGENT = "AgenticTradingFirm/0.2 (research-paper-trading; polite-eod-archiver)"
NSE_UDIFF_URL_TEMPLATE = (
    "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{yyyymmdd}_F_0000.csv.zip"
)
YAHOO_CHART_URL_TEMPLATE = (
    "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?period1={p1}&period2={p2}&interval=1d"
)


def parse_udiff_bhavcopy_csv(
    csv_text: str,
    *,
    expected_date: date | None = None,
    series_filter: frozenset[str] = frozenset({"EQ"}),
    symbols: frozenset[str] | None = None,
) -> list[OhlcvBar]:
    """Parse an official NSE UDiFF CM EOD bhavcopy CSV into exact Decimal OhlcvBar rows."""
    reader = csv.DictReader(io.StringIO(csv_text))
    bars: list[OhlcvBar] = []
    for row in reader:
        series = str(row.get("SctySrs") or "").strip().upper()
        if series_filter and series not in series_filter:
            continue
        sym = str(row.get("TckrSymb") or "").strip().upper()
        if not sym or (symbols is not None and sym not in symbols):
            continue
        raw_dt = str(row.get("TradDt") or "").strip()
        trade_day = date.fromisoformat(raw_dt) if raw_dt else expected_date
        if trade_day is None:
            continue
        isin = str(row.get("ISIN") or "").strip().upper()
        bars.append(
            OhlcvBar(
                trade_date=trade_day,
                symbol=sym,
                open=Decimal(str(row["OpnPric"]).strip()),
                high=Decimal(str(row["HghPric"]).strip()),
                low=Decimal(str(row["LwPric"]).strip()),
                close=Decimal(str(row["ClsPric"]).strip()),
                volume=int(Decimal(str(row.get("TtlTradgVol") or "0").strip())),
                isin=isin,
            )
        )
    return sorted(bars, key=lambda b: (b.trade_date, b.symbol))


def parse_bhavcopy_zip_bytes(
    zip_bytes: bytes,
    *,
    expected_date: date | None = None,
    symbols: frozenset[str] | None = None,
) -> tuple[list[OhlcvBar], str]:
    """Extract and parse the CSV inside an official NSE UDiFF ZIP archive; return (bars, sha256)."""
    digest = hashlib.sha256(zip_bytes).hexdigest()
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        if not csv_names:
            raise ValueError("Bhavcopy ZIP archive contains no CSV file")
        csv_text = zf.read(csv_names[0]).decode("utf-8-sig")
    bars = parse_udiff_bhavcopy_csv(csv_text, expected_date=expected_date, symbols=symbols)
    return bars, digest


class NseBhavcopyAdapter:
    """Implements PriceHistoryPort using official NSE UDiFF EOD bhavcopy ZIP archives."""

    def __init__(
        self,
        *,
        cache_dir: Path,
        clock: ClockPort,
        user_agent: str = DEFAULT_USER_AGENT,
        min_interval_seconds: float = 1.0,
        max_retries: int = 3,
        timeout_seconds: float = 20.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        http_get_fn: Callable[[str, dict[str, str], float], httpx.Response] | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._user_agent = user_agent
        self._min_interval = min_interval_seconds
        self._max_retries = max_retries
        self._timeout = timeout_seconds
        self._sleep = sleep_fn
        self._http_get = http_get_fn or self._default_get
        self._last_request_ts: float | None = None

    @staticmethod
    def _default_get(url: str, headers: dict[str, str], timeout: float) -> httpx.Response:
        return httpx.get(url, headers=headers, timeout=timeout, follow_redirects=True)

    def _throttle(self) -> None:
        if self._last_request_ts is not None and self._min_interval > 0:
            elapsed = self._clock.now_utc().timestamp() - self._last_request_ts
            if elapsed < self._min_interval:
                self._sleep(self._min_interval - elapsed)
        self._last_request_ts = self._clock.now_utc().timestamp()

    def _download_day_zip(self, trade_day: date) -> tuple[bytes, str] | None:
        url = NSE_UDIFF_URL_TEMPLATE.format(yyyymmdd=trade_day.strftime("%Y%m%d"))
        cache_file = self.cache_dir / f"BhavCopy_NSE_CM_{trade_day.strftime('%Y%m%d')}.csv.zip"
        if cache_file.exists():
            return cache_file.read_bytes(), url

        headers = {"User-Agent": self._user_agent, "Accept": "application/zip"}
        for attempt in range(self._max_retries):
            self._throttle()
            resp = self._http_get(url, headers, self._timeout)
            if resp.status_code == 200:
                data = resp.content
                cache_file.write_bytes(data)
                return data, url
            if resp.status_code == 404:
                return None  # Holiday / non-trading day or unpublished date
            if attempt + 1 < self._max_retries:
                self._sleep(float(2**attempt))
        raise RuntimeError(
            f"NSE bhavcopy fetch failed for {trade_day.isoformat()} after {self._max_retries} attempts"
        )

    def fetch_eod_bars(
        self,
        *,
        start_date: date,
        end_date: date,
        symbols: Sequence[str] | None = None,
    ) -> tuple[list[OhlcvBar], DataProvenance]:
        sym_filter = frozenset(s.upper() for s in symbols) if symbols is not None else None
        all_bars: list[OhlcvBar] = []
        cur = start_date
        while cur <= end_date:
            if cur.weekday() < 5:
                result = self._download_day_zip(cur)
                if result is not None:
                    zip_bytes, _ = result
                    day_bars, _ = parse_bhavcopy_zip_bytes(
                        zip_bytes, expected_date=cur, symbols=sym_filter
                    )
                    all_bars.extend(day_bars)
            cur += timedelta(days=1)

        close_notes: list[str] = []
        if end_date >= date(2026, 8, 3):
            close_notes.append(
                "2026-08-03 CAS phase-1 break (SEBI HO/47/11/11(3)2025-MRD-POD2/I/2765/2026, 16 Jan 2026; "
                "NSE/CMTR/73362 SOP, NSE/CMTR/75479 mock/go-live): derivative-eligible cash stocks moved from "
                "last-30-min VWAP close to Closing Auction Session (15:15-15:35 IST; ref VWAP 15:00-15:15)."
            )
        if end_date >= date(2026, 12, 7):
            close_notes.append(
                "2026-12-07 CAS revision (SEBI HO/47/11/11(3)2025-MRD-POD2/I/23843/2026, 15 Oct 2026; "
                "NSE/CMTR/77754 mock/go-live, NSE/SURV/77779): 10-min CAS (15:30-15:40 IST; ref VWAP last 15 min of CTS); "
                "expiring derivatives settle on last-30-min CTS VWAP. Para 4.8 limit/iceberg carry-forward effective 2027-02-08."
            )

        all_bars.sort(key=lambda b: (b.trade_date, b.symbol))
        prov = DataProvenance(
            source_name="nse_udiff_bhavcopy",
            source_url="https://nsearchives.nseindia.com/content/cm/",
            retrieved_at=self._clock.now_utc(),
            adjustment_method="raw_unadjusted_eod",
            license_note=(
                "Official NSE India EOD UDiFF bhavcopy archive; NSE Website Terms of Use prohibit "
                "systematic/automated scraping without consent — explicit CLI import only unless licensed."
            ),
            content_hash=compute_bars_hash(all_bars),
            is_official=True,
            is_synthetic=False,
            close_methodology_notes=tuple(close_notes),
        )
        return all_bars, prov


def parse_yahoo_chart_json(symbol: str, payload: dict[str, Any]) -> list[OhlcvBar]:
    """Parse an UNOFFICIAL Yahoo Finance v8 chart JSON payload into OhlcvBar rows."""
    results = payload.get("chart", {}).get("result") or []
    if not results:
        return []
    res = results[0]
    timestamps = res.get("timestamp") or []
    quote = (res.get("indicators", {}).get("quote") or [{}])[0]
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    vols = quote.get("volume") or []

    bars: list[OhlcvBar] = []
    for idx, ts in enumerate(timestamps):
        if (
            idx >= len(closes)
            or closes[idx] is None
            or opens[idx] is None
            or highs[idx] is None
            or lows[idx] is None
        ):
            continue
        trade_day = datetime.fromtimestamp(int(ts), tz=UTC).date()
        bars.append(
            OhlcvBar(
                trade_date=trade_day,
                symbol=symbol.upper(),
                open=Decimal(str(round(float(opens[idx]), 4))),
                high=Decimal(str(round(float(highs[idx]), 4))),
                low=Decimal(str(round(float(lows[idx]), 4))),
                close=Decimal(str(round(float(closes[idx]), 4))),
                volume=int(vols[idx] or 0) if idx < len(vols) else 0,
            )
        )
    return sorted(bars, key=lambda b: (b.trade_date, b.symbol))


class YahooFinanceUnofficialAdapter:
    """Secondary UNOFFICIAL cross-check adapter (flagged is_official=False)."""

    def __init__(
        self,
        *,
        clock: ClockPort,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout_seconds: float = 20.0,
        http_get_fn: Callable[[str, dict[str, str], float], httpx.Response] | None = None,
    ) -> None:
        self._clock = clock
        self._user_agent = user_agent
        self._timeout = timeout_seconds
        self._http_get = http_get_fn or (
            lambda url, headers, timeout: httpx.get(
                url, headers=headers, timeout=timeout, follow_redirects=True
            )
        )

    def fetch_eod_bars(
        self,
        *,
        start_date: date,
        end_date: date,
        symbols: Sequence[str] | None = None,
    ) -> tuple[list[OhlcvBar], DataProvenance]:
        if not symbols:
            raise ValueError("YahooFinanceUnofficialAdapter requires explicit symbol list")
        p1 = int(datetime(start_date.year, start_date.month, start_date.day, tzinfo=UTC).timestamp())
        p2 = int(
            datetime(end_date.year, end_date.month, end_date.day, 23, 59, 59, tzinfo=UTC).timestamp()
        )
        headers = {"User-Agent": self._user_agent}
        bars: list[OhlcvBar] = []
        for sym in symbols:
            ticker = sym if "." in sym else f"{sym.upper()}.NS"
            url = YAHOO_CHART_URL_TEMPLATE.format(ticker=ticker, p1=p1, p2=p2)
            resp = self._http_get(url, headers, self._timeout)
            if resp.status_code == 200:
                bars.extend(parse_yahoo_chart_json(sym.upper(), resp.json()))
        bars.sort(key=lambda b: (b.trade_date, b.symbol))
        prov = DataProvenance(
            source_name="yahoo_finance_unofficial",
            source_url="https://query1.finance.yahoo.com/v8/finance/chart/",
            retrieved_at=self._clock.now_utc(),
            adjustment_method="unadjusted_chart_quote_unofficial",
            license_note=(
                "UNOFFICIAL public endpoint — secondary cross-check only; NOT authoritative "
                "for live trading or commercial redistribution."
            ),
            content_hash=compute_bars_hash(bars),
            is_official=False,
            is_synthetic=False,
        )
        return bars, prov
