"""NIFTY 100 cross-sectional momentum signal with point-in-time membership and AI veto hook (PDF Part 5)."""

from __future__ import annotations

import pandas as pd

from trading_firm.config import StrategyConfig
from trading_firm.strategy.regime import compute_exposure_scale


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
    veto_symbols: set[str] | None = None,
    max_position_pct: float = 10.0,
) -> tuple[dict[str, float], list[str]]:
    """Compute target portfolio weights strictly using data <= as_of_date.

    Returns (target_weights_dict, vetoed_symbols_encountered).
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
    scores: list[tuple[str, float]] = []

    for sym in close_upto_t.columns:
        if members and sym not in members:
            continue
        series = close_upto_t[sym]
        p_end = float(series.iloc[end_idx])
        p_start = float(series.iloc[start_idx])
        if pd.isna(p_end) or pd.isna(p_start) or p_start <= 0 or p_end <= 0:
            continue
        scores.append((str(sym), (p_end / p_start) - 1.0))

    scores.sort(key=lambda x: (-x[1], x[0]))
    if not scores:
        return {}, []

    veto_set = veto_symbols if (cfg.enable_ai_veto and veto_symbols) else set()
    selected: list[str] = []
    vetoed_hit: list[str] = []

    for sym, ret_score in scores:
        if len(selected) >= cfg.top_n_holdings:
            break
        if ret_score <= 0:
            # Prefer positive momentum; skip strictly negative trailing performers
            continue
        if sym in veto_set:
            vetoed_hit.append(sym)
            continue  # AI veto can ONLY block a buy, never add or upsize
        selected.append(sym)

    if not selected:
        return {}, vetoed_hit

    exposure = compute_exposure_scale(
        ewma_ann_vol,
        target_vol_pct=cfg.ewma_vol_target_pct,
        max_gross_exposure_pct=cfg.max_gross_exposure_pct,
    )
    cap_w = max_position_pct / 100.0
    raw_w = exposure / len(selected)
    # Never violate per-stock cap (leave residual in cash rather than over-allocating)
    w = min(raw_w, cap_w)
    return {sym: round(w, 6) for sym in selected}, vetoed_hit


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
