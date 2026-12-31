"""External append-only JSONL audit chain anchor adapter (mode 0o600, fsync)."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from trading_firm.domain.types import ChainAnchor


class AppendOnlyFileAnchor:
    """Stores signed audit chain heads outside the SQLite DB to catch full rewrites or truncation."""

    def __init__(self, anchor_path: Path) -> None:
        self.anchor_path = Path(anchor_path)
        self.anchor_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def publish(self, anchor: ChainAnchor) -> None:
        line = (
            json.dumps(
                {
                    "seq": anchor.seq,
                    "entry_hash": anchor.entry_hash,
                    "anchor_signature": anchor.anchor_signature,
                    "anchored_at": anchor.anchored_at,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        with self._lock:
            fd = os.open(str(self.anchor_path), flags, 0o600)
            try:
                os.write(fd, line)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.chmod(self.anchor_path, 0o600)

    def all_anchors(self) -> list[ChainAnchor]:
        if not self.anchor_path.exists():
            return []
        anchors: list[ChainAnchor] = []
        with self._lock:
            for line in self.anchor_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                d = json.loads(line)
                anchors.append(
                    ChainAnchor(
                        seq=int(d["seq"]),
                        entry_hash=str(d["entry_hash"]),
                        anchor_signature=str(d["anchor_signature"]),
                        anchored_at=str(d["anchored_at"]),
                    )
                )
        return anchors

    def latest(self) -> ChainAnchor | None:
        all_a = self.all_anchors()
        return all_a[-1] if all_a else None
