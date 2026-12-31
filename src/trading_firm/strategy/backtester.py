"""Reproducible point-in-time backtester with full Indian costs, unseen holdout, and future-invariance test."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any

import numpy as np
import pandas as pd

from trading_firm.config import CostModelConfig, StrategyConfig
from trading_firm.models.schemas import BacktestMetrics, BacktestReport, OrderSide
from trading_firm.strategy.costs import compute_india_equity_costs
from trading_firm.strategy.momentum import apply_no_trade_band, compute_momentum_target_weights
from trading_firm.strategy.regime import compute_ewma_annualized_vol


def _is_month_rebalance(dates: list[str], i: int) -> bool:
    if i == 0:
        return False
    return dates[i][:7] != dates[i - 1][:7]


def _metrics_from_curve(
    equity: pd.Series,
    bench: pd.Series,
    exposures: pd.Series,
    *,
    initial_capital: float,
    total_costs: float,
    total_trades: int,
    turnovers: list[float],
    vetoed_signals: int,
) -> BacktestMetrics:
    if len(equity) < 2:
        d = str(equity.index[0]) if len(equity) else ""
        return BacktestMetrics(
            start_date=d,
            end_date=d,
            initial_capital_inr=initial_capital,
            final_equity_inr=initial_capital,
            total_return_pct=0.0,
            cagr_pct=0.0,
            annualized_vol_pct=0.0,
            sharpe_ratio=0.0,
            max_drawdown_pct=0.0,
            benchmark_return_pct=0.0,
            benchmark_cagr_pct=0.0,
            benchmark_sharpe=0.0,
            benchmark_max_drawdown_pct=0.0,
            excess_return_pct=0.0,
            total_costs_inr=0.0,
            total_trades=0,
            avg_turnover_pct=0.0,
            avg_exposure_pct=0.0,
            vetoed_signals=0,
        )

    eq = equity.to_numpy(dtype=float)
    bn = bench.to_numpy(dtype=float)
    n_years = max((len(eq) - 1) / 252.0, 1.0 / 252.0)

    eq_rets = np.diff(eq) / np.maximum(eq[:-1], 1e-9)
    bn_rets = np.diff(bn) / np.maximum(bn[:-1], 1e-9)

    tot_ret = (eq[-1] / eq[0] - 1.0) * 100.0
    cagr = ((eq[-1] / eq[0]) ** (1.0 / n_years) - 1.0) * 100.0
    ann_vol = float(np.std(eq_rets, ddof=1) * math.sqrt(252.0) * 100.0) if len(eq_rets) > 1 else 0.0
    sharpe = (
        float((np.mean(eq_rets) / np.std(eq_rets, ddof=1)) * math.sqrt(252.0))
        if len(eq_rets) > 1 and np.std(eq_rets, ddof=1) > 1e-12
        else 0.0
    )
    eq_peak = np.maximum.accumulate(eq)
    max_dd = float(np.max((eq_peak - eq) / np.maximum(eq_peak, 1e-9)) * 100.0)

    bn_ret = (bn[-1] / bn[0] - 1.0) * 100.0
    bn_cagr = ((bn[-1] / bn[0]) ** (1.0 / n_years) - 1.0) * 100.0
    bn_sharpe = (
        float((np.mean(bn_rets) / np.std(bn_rets, ddof=1)) * math.sqrt(252.0))
        if len(bn_rets) > 1 and np.std(bn_rets, ddof=1) > 1e-12
        else 0.0
    )
    bn_peak = np.maximum.accumulate(bn)
    bn_max_dd = float(np.max((bn_peak - bn) / np.maximum(bn_peak, 1e-9)) * 100.0)

    return BacktestMetrics(
        start_date=str(equity.index[0]),
        end_date=str(equity.index[-1]),
        initial_capital_inr=round(float(eq[0]), 2),
        final_equity_inr=round(float(eq[-1]), 2),
        total_return_pct=round(tot_ret, 2),
        cagr_pct=round(cagr, 2),
        annualized_vol_pct=round(ann_vol, 2),
        sharpe_ratio=round(sharpe, 2),
        max_drawdown_pct=round(max_dd, 2),
        benchmark_return_pct=round(bn_ret, 2),
        benchmark_cagr_pct=round(bn_cagr, 2),
        benchmark_sharpe=round(bn_sharpe, 2),
        benchmark_max_drawdown_pct=round(bn_max_dd, 2),
        excess_return_pct=round(tot_ret - bn_ret, 2),
        total_costs_inr=round(total_costs, 2),
        total_trades=total_trades,
        avg_turnover_pct=round(float(np.mean(turnovers)) * 100.0, 2) if turnovers else 0.0,
        avg_exposure_pct=round(float(exposures.mean()) * 100.0, 2) if len(exposures) else 0.0,
        vetoed_signals=vetoed_signals,
    )


def _simulate(
    close_df: pd.DataFrame,
    membership_df: pd.DataFrame,
    benchmark: pd.Series,
    strategy_cfg: StrategyConfig,
    cost_cfg: CostModelConfig,
    *,
    initial_capital_inr: float,
    max_position_pct: float = 10.0,
    veto_symbols: set[str] | None = None,
) -> dict[str, Any]:
    dates = list(close_df.index)
    bench_aligned = benchmark.reindex(dates).ffill().bfill()
    bench_rets = bench_aligned.pct_change().fillna(0.0)
    ewma_vol = compute_ewma_annualized_vol(bench_rets, lam=strategy_cfg.ewma_lambda)

    warmup = strategy_cfg.min_lookback_days + strategy_cfg.skip_recent_days
    if len(dates) <= warmup + 5:
        raise ValueError(f"Insufficient price history ({len(dates)} days) for warmup ({warmup} days).")

    cash = float(initial_capital_inr)
    shares: dict[str, float] = {}
    equity_rows: list[dict[str, Any]] = []
    signals_history: dict[str, dict[str, float]] = {}
    total_costs = 0.0
    total_trades = 0
    turnovers: list[float] = []
    vetoed_total = 0
    latest_weights: dict[str, float] = {}
    latest_vetoed: list[str] = []

    cost_split_idx = warmup + int((len(dates) - warmup) * (1.0 - strategy_cfg.holdout_split_ratio))
    in_sample_costs = 0.0
    holdout_costs = 0.0
    in_sample_trades = 0
    holdout_trades = 0
    in_sample_turnovers: list[float] = []
    holdout_turnovers: list[float] = []

    for i in range(warmup, len(dates)):
        d = dates[i]
        row_px = close_df.iloc[i]

        # Mark portfolio to market at close of day i
        holdings_val = sum(qty * float(row_px[sym]) for sym, qty in shares.items() if not pd.isna(row_px[sym]))
        equity = cash + holdings_val

        if _is_month_rebalance(dates, i) or i == warmup:
            # Strictly use prices <= day i
            close_upto_t = close_df.iloc[: i + 1]
            cur_weights = {
                sym: (qty * float(row_px[sym]) / equity)
                for sym, qty in shares.items()
                if equity > 0 and not pd.isna(row_px[sym])
            }
            raw_targets, vetoed_hit = compute_momentum_target_weights(
                close_upto_t,
                membership_df,
                d,
                float(ewma_vol.iloc[i]),
                strategy_cfg,
                veto_symbols=veto_symbols,
                max_position_pct=max_position_pct,
            )
            vetoed_total += len(vetoed_hit)
            latest_vetoed = vetoed_hit
            targets = apply_no_trade_band(cur_weights, raw_targets, strategy_cfg.no_trade_band_pct)
            signals_history[d] = dict(targets)
            latest_weights = dict(targets)

            # Rebalance portfolio with full Indian equity transaction costs + slippage
            day_turnover_inr = 0.0
            day_costs = 0.0
            day_trades = 0

            all_syms = sorted(set(shares) | set(targets))
            # Execute sells first to free cash
            for sym in all_syms:
                px = float(row_px.get(sym, np.nan))
                if pd.isna(px) or px <= 0:
                    continue
                cur_val = shares.get(sym, 0.0) * px
                tgt_val = targets.get(sym, 0.0) * equity
                diff = tgt_val - cur_val
                if diff < -100.0:
                    sell_val = min(abs(diff), cur_val)
                    cb = compute_india_equity_costs(sell_val, OrderSide.SELL, cost_cfg)
                    shares[sym] = max(0.0, shares.get(sym, 0.0) - sell_val / px)
                    if shares[sym] < 1e-6:
                        shares.pop(sym, None)
                    cash += sell_val - cb.total_all_in
                    day_costs += cb.total_all_in
                    day_turnover_inr += sell_val
                    day_trades += 1

            for sym in all_syms:
                px = float(row_px.get(sym, np.nan))
                if pd.isna(px) or px <= 0:
                    continue
                cur_val = shares.get(sym, 0.0) * px
                tgt_val = targets.get(sym, 0.0) * equity
                diff = tgt_val - cur_val
                if diff > 100.0:
                    buy_val = min(diff, max(0.0, cash / (1.0 + 0.005)))
                    if buy_val < 100.0:
                        continue
                    cb = compute_india_equity_costs(buy_val, OrderSide.BUY, cost_cfg)
                    if buy_val + cb.total_all_in > cash:
                        buy_val = max(0.0, cash - cb.total_all_in)
                        if buy_val < 100.0:
                            continue
                        cb = compute_india_equity_costs(buy_val, OrderSide.BUY, cost_cfg)
                    shares[sym] = shares.get(sym, 0.0) + buy_val / px
                    cash -= buy_val + cb.total_all_in
                    day_costs += cb.total_all_in
                    day_turnover_inr += buy_val
                    day_trades += 1

            holdings_val = sum(qty * float(row_px[sym]) for sym, qty in shares.items() if not pd.isna(row_px[sym]))
            equity = cash + holdings_val
            to_ratio = (day_turnover_inr / equity) if equity > 0 else 0.0
            total_costs += day_costs
            total_trades += day_trades
            turnovers.append(to_ratio)
            if i < cost_split_idx:
                in_sample_costs += day_costs
                in_sample_trades += day_trades
                in_sample_turnovers.append(to_ratio)
            else:
                holdout_costs += day_costs
                holdout_trades += day_trades
                holdout_turnovers.append(to_ratio)

        exposure = (holdings_val / equity) if equity > 0 else 0.0
        bench_norm = float(bench_aligned.iloc[i]) / float(bench_aligned.iloc[warmup]) * initial_capital_inr
        equity_rows.append(
            {
                "date": d,
                "equity": round(equity, 2),
                "benchmark": round(bench_norm, 2),
                "exposure_pct": round(exposure * 100.0, 2),
                "ewma_vol_pct": round(float(ewma_vol.iloc[i]) * 100.0, 2),
                "segment": "in_sample" if i < cost_split_idx else "unseen_holdout",
            }
        )

    eq_s = pd.Series([r["equity"] for r in equity_rows], index=[r["date"] for r in equity_rows])
    bn_s = pd.Series([r["benchmark"] for r in equity_rows], index=[r["date"] for r in equity_rows])
    ex_s = pd.Series([r["exposure_pct"] / 100.0 for r in equity_rows], index=[r["date"] for r in equity_rows])
    is_len = max(2, cost_split_idx - warmup)

    full_metrics = _metrics_from_curve(
        eq_s, bn_s, ex_s,
        initial_capital=initial_capital_inr,
        total_costs=total_costs,
        total_trades=total_trades,
        turnovers=turnovers,
        vetoed_signals=vetoed_total,
    )
    in_sample_metrics = _metrics_from_curve(
        eq_s.iloc[:is_len], bn_s.iloc[:is_len], ex_s.iloc[:is_len],
        initial_capital=float(eq_s.iloc[0]),
        total_costs=in_sample_costs,
        total_trades=in_sample_trades,
        turnovers=in_sample_turnovers,
        vetoed_signals=0,
    )
    holdout_metrics = _metrics_from_curve(
        eq_s.iloc[is_len:], bn_s.iloc[is_len:], ex_s.iloc[is_len:],
        initial_capital=float(eq_s.iloc[is_len]),
        total_costs=holdout_costs,
        total_trades=holdout_trades,
        turnovers=holdout_turnovers,
        vetoed_signals=vetoed_total,
    )

    last_d = dates[-1]
    latest_prices = {
        str(sym): round(float(close_df.loc[last_d, sym]), 2)
        for sym in close_df.columns
        if not pd.isna(close_df.loc[last_d, sym])
    }

    return {
        "equity_rows": equity_rows,
        "signals_history": signals_history,
        "full": full_metrics,
        "in_sample": in_sample_metrics,
        "unseen_holdout": holdout_metrics,
        "latest_weights": latest_weights,
        "latest_date": last_d,
        "latest_prices": latest_prices,
        "latest_ewma_vol_pct": round(float(ewma_vol.iloc[-1]) * 100.0, 2),
        "latest_vetoed": latest_vetoed,
    }


def verify_future_invariance(
    close_df: pd.DataFrame,
    membership_df: pd.DataFrame,
    benchmark: pd.Series,
    strategy_cfg: StrategyConfig,
    cost_cfg: CostModelConfig,
    *,
    initial_capital_inr: float,
    max_position_pct: float = 10.0,
    veto_symbols: set[str] | None = None,
) -> bool:
    """Mutate future prices/benchmark after a cutoff date and verify ALL prior signals are unchanged."""
    base = _simulate(
        close_df, membership_df, benchmark, strategy_cfg, cost_cfg,
        initial_capital_inr=initial_capital_inr,
        max_position_pct=max_position_pct,
        veto_symbols=veto_symbols,
    )
    cutoff_idx = int(len(close_df) * 0.72)
    cutoff_date = str(close_df.index[cutoff_idx])

    mutated_close = close_df.copy()
    mutated_close.iloc[cutoff_idx + 1 :] = mutated_close.iloc[cutoff_idx + 1 :] * 2.5
    mutated_bench = benchmark.copy()
    mutated_bench.iloc[cutoff_idx + 1 :] = mutated_bench.iloc[cutoff_idx + 1 :] * 0.4

    perturbed = _simulate(
        mutated_close, membership_df, mutated_bench, strategy_cfg, cost_cfg,
        initial_capital_inr=initial_capital_inr,
        max_position_pct=max_position_pct,
        veto_symbols=veto_symbols,
    )
    for d, w in base["signals_history"].items():
        if d <= cutoff_date:
            if perturbed["signals_history"].get(d) != w:
                return False
    return True


def run_backtest_suite(
    close_df: pd.DataFrame,
    membership_df: pd.DataFrame,
    benchmark: pd.Series,
    strategy_cfg: StrategyConfig,
    cost_cfg: CostModelConfig,
    *,
    initial_capital_inr: float = 1_000_000.0,
    max_position_pct: float = 10.0,
    veto_symbols: set[str] | None = None,
) -> BacktestReport:
    """Run primary backtest, determinism check, future-invariance test, and no-veto comparison."""
    res1 = _simulate(
        close_df, membership_df, benchmark, strategy_cfg, cost_cfg,
        initial_capital_inr=initial_capital_inr,
        max_position_pct=max_position_pct,
        veto_symbols=veto_symbols,
    )
    res2 = _simulate(
        close_df, membership_df, benchmark, strategy_cfg, cost_cfg,
        initial_capital_inr=initial_capital_inr,
        max_position_pct=max_position_pct,
        veto_symbols=veto_symbols,
    )
    determinism_ok = res1["equity_rows"] == res2["equity_rows"]

    invariance_ok = verify_future_invariance(
        close_df, membership_df, benchmark, strategy_cfg, cost_cfg,
        initial_capital_inr=initial_capital_inr,
        max_position_pct=max_position_pct,
        veto_symbols=veto_symbols,
    )

    no_veto_metrics: BacktestMetrics | None = None
    if veto_symbols and strategy_cfg.enable_ai_veto:
        nv = _simulate(
            close_df, membership_df, benchmark, strategy_cfg, cost_cfg,
            initial_capital_inr=initial_capital_inr,
            max_position_pct=max_position_pct,
            veto_symbols=set(),
        )
        no_veto_metrics = nv["full"]

    checksum = hashlib.sha256(
        json.dumps(res1["equity_rows"], sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]

    return BacktestReport(
        strategy_name=strategy_cfg.name,
        params=strategy_cfg.model_dump(),
        full_period=res1["full"],
        in_sample=res1["in_sample"],
        unseen_holdout=res1["unseen_holdout"],
        no_veto_comparison=no_veto_metrics,
        future_invariance_passed=invariance_ok,
        determinism_passed=determinism_ok,
        pit_membership_used=not membership_df.empty,
        equity_curve=res1["equity_rows"],
        latest_target_weights=res1["latest_weights"],
        latest_date=res1["latest_date"],
        latest_prices=res1["latest_prices"],
        latest_ewma_vol_pct=res1["latest_ewma_vol_pct"],
        vetoed_symbols=res1["latest_vetoed"],
        checksum=checksum,
    )
