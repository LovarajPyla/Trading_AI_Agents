"""FxRatePort for explicit multi-currency conversion (no implicit FX math in domain/)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Protocol


class FxRatePort(Protocol):
    def get_rate(self, base: str, quote: str, as_of: date) -> Decimal: ...
