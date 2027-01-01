"""Reproducible point-in-time backtester with exact Decimal accounting, single-source-of-truth veto reporting,
dated CostSchedule reuse, HoldoutGuard enforcement, and ClockPort determinism.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import numpy as np
import pandas as pd

from trading_firm.adapters.clock import SystemClock
from trading_firm.config import CostModelConfig, StrategyConfig
from trading_firm.domain.costs import compute_india_equity_costs_decimal, resolve_cost_schedule
from trading_firm.domain.holdout import HoldoutGuard, build_holdout_split
from trading_firm.domain.types import CostSchedule, OrderSide
from trading_firm.domain.veto import (
    EMPTY_VETO_PROVIDER,
    PointInTimeVetoProvider,
    VetoEvent,
    VetoProvider,
)
from trading_firm.models.schemas import BacktestMetrics, BacktestReport
from trading_firm.ports.clock import ClockPort
from trading_firm.strategy.costs import compute_india_equity_costs
from trading_firm.strategy.momentum import apply_no_trade_band, compute_momentum_target_weights
from trading_firm.strategy.regime import compute_ewma_annualized_vol

_ZERO = Decimal("0")
_Q2 = Decimal("0.01")
_MIN_TRADE_INR = Decimal("100.00")


def _is_month_rebalance(dates: list[str], i: int) -> bool:
    if i == 0:
        return False
    return dates[i][:7] != dates[i - 1][:7]


def _quantize_inr(val: Decimal) -> Decimal:
    return val.quantize(_Q2, rounding=ROUND_HALF_UP)


def _trade_all_in_cost(
    notional: Decimal,
    side: OrderSide,
    trade_date_str: str,
    cost_cfg: CostModelConfig,
    cost_schedules: tuple[CostSchedule, ...] | None,
) -> Decimal:
    if cost_schedules:
        sched = resolve_cost_schedule(date.fromisoformat(trade_date_str), cost_schedules)
        return compute_india_equity_costs_decimal(notional, side, sched).total_all_in
    cb = compute_india_equity_costs(float(notional), side, cost_cfg)
    return Decimal(str(cb.total_all_in))


def _metrics_from_curve(
    equity: pd.Series,
    bench: pd.Series,
    exposures: pd.Series,
    *,
    initial_capital: Decimal,
    total_costs: Decimal,
    total_trades: int,
    turnovers: list[float],
    vetoed_signals: int,
) -> BacktestMetrics:
    if len(equity) < 2:
        d = str(equity.index[0]) if len(equity) else ""
        cap = float(_quantize_inr(initial_capital))
        return BacktestMetrics(
            start_date=d,
            end_date=d,
            initial_capital_inr=cap,
            final_equity_inr=cap,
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
            vetoed_signals=vetoed_signals,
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
        total_costs_inr=float(_quantize_inr(total_costs)),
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
    initial_capital_inr: Decimal,
    max_position_pct: Decimal = Decimal("10.0"),
    veto_provider: VetoProvider | None = None,
    cost_schedules: tuple[CostSchedule, ...] | None = None,
    holdout_start: date | None = None,
) -> dict[str, Any]:
    dates = list(close_df.index)
    bench_aligned = benchmark.reindex(dates).ffill().bfill()
    bench_rets = bench_aligned.pct_change().fillna(0.0)
    ewma_vol = compute_ewma_annualized_vol(bench_rets, lam=strategy_cfg.ewma_lambda)

    warmup = strategy_cfg.min_lookback_days + strategy_cfg.skip_recent_days
    if len(dates) <= warmup + 5:
        raise ValueError(f"Insufficient price history ({len(dates)} days) for warmup ({warmup} days).")

    if holdout_start is not None:
        cutoff_iso = holdout_start.isoformat()
        holdout_idx = next((idx for idx, d in enumerate(dates) if d >= cutoff_iso), len(dates))
        cost_split_idx = max(warmup + 2, holdout_idx)
    else:
        cost_split_idx = warmup + int((len(dates) - warmup) * (1.0 - strategy_cfg.holdout_split_ratio))

    cash = _quantize_inr(initial_capital_inr)
    shares: dict[str, Decimal] = {}
    equity_rows: list[dict[str, Any]] = []
    signals_history: dict[str, dict[str, float]] = {}
    total_costs = _ZERO
    total_trades = 0
    turnovers: list[float] = []
    latest_weights: dict[str, float] = {}

    vetoed_trades: list[dict[str, Any]] = []
    in_sample_vetoes = 0
    holdout_vetoes = 0

    in_sample_costs = _ZERO
    holdout_costs = _ZERO
    in_sample_trades = 0
    holdout_trades = 0
    in_sample_turnovers: list[float] = []
    holdout_turnovers: list[float] = []

    for i in range(warmup, len(dates)):
        d = dates[i]
        segment = "in_sample" if i < cost_split_idx else "unseen_holdout"
        row_px = close_df.iloc[i]

        holdings_val = _ZERO
        for sym, qty in shares.items():
            raw_px = row_px[sym]
            if not pd.isna(raw_px):
                holdings_val += qty * Decimal(str(raw_px))
        equity = cash + holdings_val

        if _is_month_rebalance(dates, i) or i == warmup:
            close_upto_t = close_df.iloc[: i + 1]
            cur_weights = {
                sym: float((qty * Decimal(str(row_px[sym]))) / equity)
                for sym, qty in shares.items()
                if equity > _ZERO and not pd.isna(row_px[sym])
            }
            raw_targets, vetoed_hit = compute_momentum_target_weights(
                close_upto_t,
                membership_df,
                d,
                float(ewma_vol.iloc[i]),
                strategy_cfg,
                veto_provider=veto_provider,
                max_position_pct=max_position_pct,
            )
            if vetoed_hit:
                if segment == "in_sample":
                    in_sample_vetoes += len(vetoed_hit)
                else:
                    holdout_vetoes += len(vetoed_hit)
                for sym in vetoed_hit:
                    vetoed_trades.append(
                        {
                            "date": d,
                            "symbol": sym,
                            "segment": segment,
                            "reason": "adverse_sentiment_veto",
                        }
                    )

            targets = apply_no_trade_band(cur_weights, raw_targets, strategy_cfg.no_trade_band_pct)
            signals_history[d] = dict(targets)
            latest_weights = dict(targets)

            day_turnover_inr = _ZERO
            day_costs = _ZERO
            day_trades = 0
            all_syms = sorted(set(shares) | set(targets))

            # Execute sells first to free cash (exact Decimal accounting)
            for sym in all_syms:
                raw_px = row_px.get(sym, np.nan)
                if pd.isna(raw_px):
                    continue
                px = Decimal(str(raw_px))
                if px <= _ZERO:
                    continue
                cur_val = shares.get(sym, _ZERO) * px
                tgt_val = Decimal(str(targets.get(sym, 0.0))) * equity
                diff = tgt_val - cur_val
                if diff < -_MIN_TRADE_INR:
                    sell_val = min(abs(diff), cur_val)
                    all_in = _trade_all_in_cost(sell_val, OrderSide.SELL, d, cost_cfg, cost_schedules)
                    rem = max(_ZERO, shares.get(sym, _ZERO) - (sell_val / px))
                    if rem < Decimal("0.000001"):
                        shares.pop(sym, None)
                    else:
                        shares[sym] = rem
                    cash = _quantize_inr(cash + sell_val - all_in)
                    day_costs += all_in
                    day_turnover_inr += sell_val
                    day_trades += 1

            for sym in all_syms:
                raw_px = row_px.get(sym, np.nan)
                if pd.isna(raw_px):
                    continue
                px = Decimal(str(raw_px))
                if px <= _ZERO:
                    continue
                cur_val = shares.get(sym, _ZERO) * px
                tgt_val = Decimal(str(targets.get(sym, 0.0))) * equity
                diff = tgt_val - cur_val
                if diff > _MIN_TRADE_INR:
                    buy_val = min(diff, max(_ZERO, cash / Decimal("1.005")))
                    if buy_val < _MIN_TRADE_INR:
                        continue
                    all_in = _trade_all_in_cost(buy_val, OrderSide.BUY, d, cost_cfg, cost_schedules)
                    if buy_val + all_in > cash:
                        buy_val = max(_ZERO, cash - all_in)
                        if buy_val < _MIN_TRADE_INR:
                            continue
                        all_in = _trade_all_in_cost(buy_val, OrderSide.BUY, d, cost_cfg, cost_schedules)
                    shares[sym] = shares.get(sym, _ZERO) + (buy_val / px)
                    cash = _quantize_inr(cash - buy_val - all_in)
                    day_costs += all_in
                    day_turnover_inr += buy_val
                    day_trades += 1

            holdings_val = _ZERO
            for sym, qty in shares.items():
                raw_px = row_px[sym]
                if not pd.isna(raw_px):
                    holdings_val += qty * Decimal(str(raw_px))
            equity = cash + holdings_val
            to_ratio = float(day_turnover_inr / equity) if equity > _ZERO else 0.0
            total_costs += day_costs
            total_trades += day_trades
            turnovers.append(to_ratio)
            if segment == "in_sample":
                in_sample_costs += day_costs
                in_sample_trades += day_trades
                in_sample_turnovers.append(to_ratio)
            else:
                holdout_costs += day_costs
                holdout_trades += day_trades
                holdout_turnovers.append(to_ratio)

        exposure = float(holdings_val / equity) if equity > _ZERO else 0.0
        bench_norm = float(bench_aligned.iloc[i]) / float(bench_aligned.iloc[warmup]) * float(initial_capital_inr)
        equity_rows.append(
            {
                "date": d,
                "equity": float(_quantize_inr(equity)),
                "benchmark": round(bench_norm, 2),
                "exposure_pct": round(exposure * 100.0, 2),
                "ewma_vol_pct": round(float(ewma_vol.iloc[i]) * 100.0, 2),
                "segment": segment,
            }
        )

    eq_s = pd.Series([r["equity"] for r in equity_rows], index=[r["date"] for r in equity_rows])
    bn_s = pd.Series([r["benchmark"] for r in equity_rows], index=[r["date"] for r in equity_rows])
    ex_s = pd.Series([r["exposure_pct"] / 100.0 for r in equity_rows], index=[r["date"] for r in equity_rows])
    is_len = max(2, min(len(eq_s), cost_split_idx - warmup))

    full_metrics = _metrics_from_curve(
        eq_s, bn_s, ex_s,
        initial_capital=initial_capital_inr,
        total_costs=total_costs,
        total_trades=total_trades,
        turnovers=turnovers,
        vetoed_signals=in_sample_vetoes + holdout_vetoes,
    )
    in_sample_metrics = _metrics_from_curve(
        eq_s.iloc[:is_len], bn_s.iloc[:is_len], ex_s.iloc[:is_len],
        initial_capital=Decimal(str(eq_s.iloc[0])),
        total_costs=in_sample_costs,
        total_trades=in_sample_trades,
        turnovers=in_sample_turnovers,
        vetoed_signals=in_sample_vetoes,
    )
    holdout_metrics = _metrics_from_curve(
        eq_s.iloc[is_len:], bn_s.iloc[is_len:], ex_s.iloc[is_len:],
        initial_capital=Decimal(str(eq_s.iloc[is_len])) if is_len < len(eq_s) else _ZERO,
        total_costs=holdout_costs,
        total_trades=holdout_trades,
        turnovers=holdout_turnovers,
        vetoed_signals=holdout_vetoes,
    )

    last_d = dates[-1]
    latest_prices = {
        str(sym): round(float(close_df.loc[last_d, sym]), 2)
        for sym in close_df.columns
        if not pd.isna(close_df.loc[last_d, sym])
    }
    unique_vetoed = sorted({t["symbol"] for t in vetoed_trades})
    checksum = hashlib.sha256(
        json.dumps(equity_rows, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]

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
        "vetoed_trades": vetoed_trades,
        "vetoed_symbols": unique_vetoed,
        "checksum": checksum,
    }


def verify_future_invariance(
    close_df: pd.DataFrame,
    membership_df: pd.DataFrame,
    benchmark: pd.Series,
    strategy_cfg: StrategyConfig,
    cost_cfg: CostModelConfig,
    *,
    initial_capital_inr: Decimal,
    max_position_pct: Decimal = Decimal("10.0"),
    veto_provider: VetoProvider | None = None,
    cost_schedules: tuple[CostSchedule, ...] | None = None,
    holdout_start: date | None = None,
) -> bool:
    """Mutate future prices/benchmark AND add a future veto event after cutoff; verify prior signals unchanged."""
    base = _simulate(
        close_df, membership_df, benchmark, strategy_cfg, cost_cfg,
        initial_capital_inr=initial_capital_inr,
        max_position_pct=max_position_pct,
        veto_provider=veto_provider,
        cost_schedules=cost_schedules,
        holdout_start=holdout_start,
    )
    cutoff_idx = int(len(close_df) * 0.72)
    cutoff_date = str(close_df.index[cutoff_idx])
    future_date = date.fromisoformat(str(close_df.index[min(cutoff_idx + 1, len(close_df) - 1)]))

    mutated_close = close_df.copy()
    mutated_close.iloc[cutoff_idx + 1 :] = mutated_close.iloc[cutoff_idx + 1 :] * 2.5
    mutated_bench = benchmark.copy()
    mutated_bench.iloc[cutoff_idx + 1 :] = mutated_bench.iloc[cutoff_idx + 1 :] * 0.4

    # Inject a future adverse veto on every symbol dated strictly after cutoff_date
    existing_events = (
        veto_provider.events if isinstance(veto_provider, PointInTimeVetoProvider) else ()
    )
    future_events = tuple(
        VetoEvent(symbol=str(sym), published_at=future_date, reason="future_invariance_probe")
        for sym in close_df.columns
    )
    perturbed_provider = PointInTimeVetoProvider(
        (*existing_events, *future_events),
        lag_days=strategy_cfg.veto_lag_days,
        expiry_days=strategy_cfg.veto_expiry_days,
    )

    perturbed = _simulate(
        mutated_close, membership_df, mutated_bench, strategy_cfg, cost_cfg,
        initial_capital_inr=initial_capital_inr,
        max_position_pct=max_position_pct,
        veto_provider=perturbed_provider,
        cost_schedules=cost_schedules,
        holdout_start=holdout_start,
    )
    for d, w in base["signals_history"].items():
        if d <= cutoff_date and perturbed["signals_history"].get(d) != w:
            return False
    return True


def run_backtest_suite(
    close_df: pd.DataFrame,
    membership_df: pd.DataFrame,
    benchmark: pd.Series,
    strategy_cfg: StrategyConfig,
    cost_cfg: CostModelConfig,
    *,
    initial_capital_inr: float | Decimal = Decimal("1000000.00"),
    max_position_pct: float | Decimal = Decimal("10.0"),
    veto_provider: VetoProvider | None = None,
    cost_schedules: tuple[CostSchedule, ...] | None = None,
    holdout_start: date | None = None,
    in_sample_only: bool = False,
    clock: ClockPort | None = None,
) -> BacktestReport:
    """Run deterministic backtest with point-in-time veto, side-by-side no-veto baseline, and HoldoutGuard."""
    clk = clock or SystemClock()
    init_cap = Decimal(str(initial_capital_inr))
    cap_pct = Decimal(str(max_position_pct))
    resolved_holdout_start = holdout_start or strategy_cfg.holdout_start

    work_close = close_df
    work_bench = benchmark
    if in_sample_only:
        guard = HoldoutGuard(build_holdout_split(resolved_holdout_start))
        cutoff = guard.in_sample_cutoff_iso()
        work_close = close_df.loc[close_df.index < cutoff]
        work_bench = benchmark.loc[benchmark.index < cutoff]
        guard.assert_in_sample_dates(work_close.index.tolist())

    res1 = _simulate(
        work_close, membership_df, work_bench, strategy_cfg, cost_cfg,
        initial_capital_inr=init_cap,
        max_position_pct=cap_pct,
        veto_provider=veto_provider,
        cost_schedules=cost_schedules,
        holdout_start=resolved_holdout_start,
    )
    res2 = _simulate(
        work_close, membership_df, work_bench, strategy_cfg, cost_cfg,
        initial_capital_inr=init_cap,
        max_position_pct=cap_pct,
        veto_provider=veto_provider,
        cost_schedules=cost_schedules,
        holdout_start=resolved_holdout_start,
    )
    determinism_ok = res1["equity_rows"] == res2["equity_rows"]

    invariance_ok = verify_future_invariance(
        work_close, membership_df, work_bench, strategy_cfg, cost_cfg,
        initial_capital_inr=init_cap,
        max_position_pct=cap_pct,
        veto_provider=veto_provider,
        cost_schedules=cost_schedules,
        holdout_start=resolved_holdout_start,
    )

    # Always compute no-veto baseline using identical code path (single source of truth for D1!)
    nv = _simulate(
        work_close, membership_df, work_bench, strategy_cfg, cost_cfg,
        initial_capital_inr=init_cap,
        max_position_pct=cap_pct,
        veto_provider=EMPTY_VETO_PROVIDER,
        cost_schedules=cost_schedules,
        holdout_start=resolved_holdout_start,
    )

    return BacktestReport(
        strategy_name=strategy_cfg.name,
        params=strategy_cfg.model_dump(mode="json"),
        full_period=res1["full"],
        in_sample=res1["in_sample"],
        unseen_holdout=res1["unseen_holdout"],
        no_veto_comparison=nv["full"],
        no_veto_checksum=nv["checksum"],
        vetoed_trades=res1["vetoed_trades"],
        holdout_start=resolved_holdout_start.isoformat(),
        veto_lag_days=strategy_cfg.veto_lag_days,
        veto_expiry_days=strategy_cfg.veto_expiry_days,
        in_sample_only=in_sample_only,
        evaluated_at=clk.now_utc().isoformat(),
        future_invariance_passed=invariance_ok,
        determinism_passed=determinism_ok,
        pit_membership_used=not membership_df.empty,
        equity_curve=res1["equity_rows"],
        latest_target_weights=res1["latest_weights"],
        latest_date=res1["latest_date"],
        latest_prices=res1["latest_prices"],
        latest_ewma_vol_pct=res1["latest_ewma_vol_pct"],
        vetoed_symbols=res1["vetoed_symbols"],
        checksum=res1["checksum"],
    )
