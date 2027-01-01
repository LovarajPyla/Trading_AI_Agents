"""NIFTY 100 cross-sectional momentum signal with non-substituting AI veto and exact Decimal weights."""

from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

import pandas as pd

from trading_firm.config import StrategyConfig
from trading_firm.domain.membership import MembershipCoverageError
from trading_firm.domain.veto import VetoProvider
from trading_firm.strategy.regime import compute_exposure_scale

_Q6 = Decimal("0.000001")
_HUNDRED = Decimal("100")


def active_members_on_date(membership_df: pd.DataFrame, as_of_date: str) -> set[str]:
    if membership_df.empty:
        return set()
    mask = (membership_df["start_date"] <= as_of_date) & (membership_df["end_date"] >= as_of_date)
    return set(membership_df.loc[mask, "symbol"].astype(str).tolist())


def compute_momentum_target_weights(
    close_upto_t: pd.DataFrame,
    membership_df: pd.DataFrame,
    as_of_date: str,
    ewma_ann_vol: float,
    cfg: StrategyConfig,
    *,
    veto_provider: VetoProvider | None = None,
    max_position_pct: float | Decimal = Decimal("10.0"),
) -> tuple[dict[str, float], list[str]]:
    """Compute target portfolio weights strictly using data <= as_of_date.

    AI veto invariants (D1 + B2):
    1. Select top-N positive-momentum stocks FIRST (independent of active vetoes).
    2. Compute per-slot equal weight from the UNVETOED basket size N.
    3. Query ``veto_provider.active_vetoes_on(as_of_date)`` so ONLY announcements
       published on or before ``as_of_date`` (minus lag, within expiry) can veto.
    4. Remove any vetoed symbol — leaving its slot in CASH (never substitute rank #N+1
       and never rescale/increase any remaining stock's weight).
    """
    if close_upto_t.empty or len(close_upto_t) < cfg.min_lookback_days + cfg.skip_recent_days:
        return {}, []

    lookback = min(cfg.lookback_days, len(close_upto_t) - 1)
    skip = cfg.skip_recent_days
    if lookback <= skip + 20:
        return {}, []

    end_idx = -(skip + 1)
    start_idx = -lookback
    members = active_members_on_date(membership_df, as_of_date)
    if not members:
        raise MembershipCoverageError(
            f"No active point-in-time index constituents on {as_of_date}; refusing silent "
            f"fallback to all symbols in the price table (P2)."
        )
    scores: list[tuple[str, Decimal]] = []

    for sym in close_upto_t.columns:
        if sym not in members:
            continue
        series = close_upto_t[sym]
        raw_end = series.iloc[end_idx]
        raw_start = series.iloc[start_idx]
        if pd.isna(raw_end) or pd.isna(raw_start):
            continue
        p_end = Decimal(str(raw_end))
        p_start = Decimal(str(raw_start))
        if p_start <= Decimal("0") or p_end <= Decimal("0"):
            continue
        scores.append((str(sym), (p_end / p_start) - Decimal("1")))

    scores.sort(key=lambda x: (-x[1], x[0]))
    if not scores:
        return {}, []

    # Step 1: Select top-N positive momentum stocks WITHOUT looking at active vetoes
    candidates: list[str] = []
    for sym, ret_score in scores:
        if len(candidates) >= cfg.top_n_holdings:
            break
        if ret_score <= Decimal("0"):
            continue
        candidates.append(sym)

    if not candidates:
        return {}, []

    # Step 2: Compute equal per-slot Decimal weight from original basket size len(candidates)
    exposure = Decimal(
        str(
            compute_exposure_scale(
                ewma_ann_vol,
                target_vol_pct=cfg.ewma_vol_target_pct,
                max_gross_exposure_pct=cfg.max_gross_exposure_pct,
            )
        )
    )
    cap_w = Decimal(str(max_position_pct)) / _HUNDRED
    slot_w = min(exposure / Decimal(len(candidates)), cap_w).quantize(_Q6, rounding=ROUND_HALF_UP)

    # Step 3: Remove point-in-time vetoed symbols (leave slot in cash — NEVER substitute or upsize!)
    veto_set: frozenset[str] = (
        veto_provider.active_vetoes_on(date.fromisoformat(as_of_date))
        if (cfg.enable_ai_veto and veto_provider is not None)
        else frozenset()
    )
    vetoed_hit: list[str] = []
    weights: dict[str, float] = {}
    for sym in candidates:
        if sym in veto_set:
            vetoed_hit.append(sym)
            continue
        weights[sym] = float(slot_w)

    return weights, vetoed_hit


def apply_no_trade_band(
    current_weights: dict[str, float],
    target_weights: dict[str, float],
    no_trade_band_pct: float = 15.0,
) -> dict[str, float]:
    """Suppress tiny rebalance adjustments within +/- no_trade_band_pct relative band."""
    band = no_trade_band_pct / 100.0
    adjusted: dict[str, float] = {}
    for sym in sorted(set(current_weights) | set(target_weights)):
        cur_w = current_weights.get(sym, 0.0)
        tgt_w = target_weights.get(sym, 0.0)
        if tgt_w == 0.0 or cur_w == 0.0:
            adjusted[sym] = tgt_w
        elif abs(tgt_w - cur_w) / max(cur_w, tgt_w) < band:
            adjusted[sym] = cur_w
        else:
            adjusted[sym] = tgt_w
    return {k: v for k, v in adjusted.items() if v > 0}
