"""Indian cash equity transaction cost model (delivery)."""

from __future__ import annotations

from dataclasses import dataclass

from trading_firm.config import CostModelConfig
from trading_firm.models.schemas import OrderSide


@dataclass(frozen=True)
class TradeCostBreakdown:
    brokerage: float
    stt: float
    exchange_txn: float
    sebi_fee: float
    stamp_duty: float
    gst: float
    slippage_cost: float
    total_charges: float
    total_all_in: float


def compute_india_equity_costs(
    notional_inr: float,
    side: OrderSide,
    cfg: CostModelConfig,
) -> TradeCostBreakdown:
    """Compute realistic NSE cash delivery charges and slippage impact."""
    notional = max(0.0, float(notional_inr))
    brokerage = cfg.brokerage_flat_inr + notional * (cfg.brokerage_pct / 100.0)
    stt = notional * (cfg.stt_delivery_pct / 100.0)
    exchange_txn = notional * (cfg.exchange_txn_pct / 100.0)
    sebi_fee = notional * (cfg.sebi_turnover_pct / 100.0)
    stamp_duty = notional * (cfg.stamp_duty_buy_pct / 100.0) if side == OrderSide.BUY else 0.0
    gst = (brokerage + exchange_txn + sebi_fee) * (cfg.gst_pct / 100.0)
    slippage_cost = notional * (cfg.slippage_bps / 10_000.0)

    total_charges = brokerage + stt + exchange_txn + sebi_fee + stamp_duty + gst
    return TradeCostBreakdown(
        brokerage=round(brokerage, 4),
        stt=round(stt, 4),
        exchange_txn=round(exchange_txn, 4),
        sebi_fee=round(sebi_fee, 4),
        stamp_duty=round(stamp_duty, 4),
        gst=round(gst, 4),
        slippage_cost=round(slippage_cost, 4),
        total_charges=round(total_charges, 4),
        total_all_in=round(total_charges + slippage_cost, 4),
    )
