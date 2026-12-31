"""TDD tests for Money value object, CurrencyMismatchError, and FxRatePort."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from trading_firm.domain.types import CurrencyMismatchError, Money


class _StubFx:
    def get_rate(self, base: str, quote: str, as_of: date) -> Decimal:
        if (base, quote) == ("USD", "INR"):
            return Decimal("84.50")
        raise ValueError(f"Missing FX rate {base}/{quote}")


def test_money_same_currency_arithmetic_and_ordering() -> None:
    a = Money(Decimal("100.25"), "INR")
    b = Money(Decimal("49.75"), "INR")
    assert a + b == Money(Decimal("150.00"), "INR")
    assert a - b == Money(Decimal("50.50"), "INR")
    assert a > b
    assert b < a
    assert a * Decimal("2") == Money(Decimal("200.50"), "INR")


def test_money_rejects_cross_currency_arithmetic_without_explicit_fx() -> None:
    inr = Money(Decimal("100.00"), "INR")
    usd = Money(Decimal("10.00"), "USD")
    with pytest.raises(CurrencyMismatchError):
        _ = inr + usd
    with pytest.raises(CurrencyMismatchError):
        _ = inr - usd
    with pytest.raises(CurrencyMismatchError):
        _ = inr < usd


def test_money_validates_iso4217_and_converts_via_fx_port() -> None:
    with pytest.raises(ValueError, match="ISO 4217"):
        Money(Decimal("10"), "rupees")
    with pytest.raises(ValueError, match="Decimal"):
        Money(10.5, "INR")  # type: ignore[arg-type]

    usd = Money(Decimal("10.00"), "USD")
    converted = usd.convert_to("INR", fx_rate=_StubFx().get_rate("USD", "INR", date(2026, 6, 1)))
    assert converted == Money(Decimal("845.00"), "INR")
