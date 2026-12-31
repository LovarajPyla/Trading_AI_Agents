"""TradingAgents-inspired numbered source citation registry ([1], [2], ...)."""

from __future__ import annotations

from threading import Lock

from trading_firm.models.schemas import SourceCitation


class SourceRegistry:
    def __init__(self) -> None:
        self._lock = Lock()
        self._items: list[SourceCitation] = []
        self._dedup: dict[tuple[str, str, str, str], SourceCitation] = {}

    def add(self, tool: str, query: str, source: str, as_of: str) -> SourceCitation:
        key = (tool, query, source, as_of)
        with self._lock:
            existing = self._dedup.get(key)
            if existing is not None:
                return existing
            item = SourceCitation(
                index=len(self._items) + 1,
                tool=tool,
                query=query,
                source=source,
                as_of=as_of,
            )
            self._items.append(item)
            self._dedup[key] = item
            return item

    def all(self) -> list[SourceCitation]:
        with self._lock:
            return list(self._items)

    def format_footer(self) -> str:
        items = self.all()
        if not items:
            return "Sources:\n(none recorded)"
        return "Sources:\n" + "\n".join(s.format_line() for s in items)
