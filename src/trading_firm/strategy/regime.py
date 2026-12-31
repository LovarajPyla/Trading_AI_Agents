"""Deterministic EWMA volatility regime engine (PDF Part 5).

Used strictly for position SIZING (never predicting direction):
- EWMA annualized volatility target (default 12%)
- Never above 100% invested
- Purely causal (changing future returns cannot change past volatility or scale)
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def compute_ewma_annualized_vol(returns: pd.Series, lam: float = 0.94, min_periods: int = 20) -> pd.Series:
    """Strictly causal EWMA volatility series (annualized, in decimal e.g. 0.12 = 12%)."""
    if returns.empty:
        return pd.Series(dtype=float)
    r = returns.fillna(0.0).to_numpy(dtype=float)
    n = len(r)
    var = np.zeros(n, dtype=float)
    seed_len = min(min_periods, n)
    init_var = float(np.var(r[:seed_len])) if seed_len > 1 else 0.0001
    if init_var <= 1e-10:
        init_var = 0.0001
    var[0] = init_var
    for t in range(1, n):
        var[t] = lam * var[t - 1] + (1.0 - lam) * (r[t - 1] ** 2)
    ann_vol = np.sqrt(np.maximum(var, 1e-10) * 252.0)
    return pd.Series(ann_vol, index=returns.index, name="ewma_ann_vol")


def compute_exposure_scale(
    ann_vol: float,
    *,
    target_vol_pct: float = 12.0,
    max_gross_exposure_pct: float = 100.0,
) -> float:
    """Scale portfolio gross exposure between 0 and max_gross_exposure_pct/100."""
    target = target_vol_pct / 100.0
    max_exp = max_gross_exposure_pct / 100.0
    if ann_vol <= 1e-6:
        return max_exp
    return float(min(max_exp, max(0.15, target / ann_vol)))
