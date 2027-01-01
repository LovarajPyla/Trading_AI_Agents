"""Immutable content-hashed market data snapshot store (0600, fsync, write-once)."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from trading_firm.domain.market_data import (
    DataProvenance,
    DataQualityReport,
    OhlcvBar,
    SurvivorshipReport,
    compute_bars_hash,
)


def _json_default(obj: Any) -> str:
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return str(obj)
    return str(obj)


class ImmutableSnapshotStore:
    """Stores reproducible EOD snapshots keyed by SHA-256 content hash."""

    def __init__(self, snapshot_dir: Path) -> None:
        self.snapshot_dir = Path(snapshot_dir)
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.snapshot_dir, 0o700)

    def save_snapshot(
        self,
        bars: Sequence[OhlcvBar],
        provenance: DataProvenance,
        quality: DataQualityReport,
        survivorship: SurvivorshipReport | None = None,
    ) -> tuple[str, Path]:
        content_hash = compute_bars_hash(bars)
        path = self.snapshot_dir / f"{content_hash}.json"
        if path.exists():
            return content_hash, path

        payload = {
            "content_hash": content_hash,
            "provenance": asdict(provenance),
            "quality_report": asdict(quality),
            "survivorship_report": asdict(survivorship) if survivorship is not None else None,
            "bars": [
                {
                    "trade_date": b.trade_date.isoformat(),
                    "symbol": b.symbol,
                    "isin": b.isin,
                    "open": str(b.open),
                    "high": str(b.high),
                    "low": str(b.low),
                    "close": str(b.close),
                    "volume": b.volume,
                }
                for b in sorted(bars, key=lambda x: (x.trade_date, x.symbol))
            ],
        }
        raw = json.dumps(payload, indent=2, sort_keys=True, default=_json_default).encode("utf-8")
        tmp_path = self.snapshot_dir / f".{content_hash}.tmp"
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, path)
            os.chmod(path, 0o600)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return content_hash, path

    def load_snapshot(self, content_hash: str) -> dict[str, Any]:
        path = self.snapshot_dir / f"{content_hash}.json"
        if not path.exists():
            raise FileNotFoundError(f"Snapshot '{content_hash}' not found at {path}")
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        bars = [
            OhlcvBar(
                trade_date=date.fromisoformat(b["trade_date"]),
                symbol=str(b["symbol"]),
                open=Decimal(str(b["open"])),
                high=Decimal(str(b["high"])),
                low=Decimal(str(b["low"])),
                close=Decimal(str(b["close"])),
                volume=int(b["volume"]),
                isin=str(b.get("isin") or ""),
            )
            for b in data["bars"]
        ]
        recomputed = compute_bars_hash(bars)
        if recomputed != content_hash:
            raise ValueError(
                f"Snapshot '{content_hash}' integrity mismatch (recomputed {recomputed})"
            )
        return data
