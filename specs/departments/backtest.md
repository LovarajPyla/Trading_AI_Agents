---
name: backtest
label: Backtesting Department
purpose: Measure honestly how a strategy would have performed out of sample after full Indian equity costs.
inputs:
  - Approved Research hypothesis
  - Clean point-in-time historical prices and NIFTY 100 membership
outputs:
  - Reproducible backtest report with costs, drawdown, stability, benchmark comparison, and single-use unseen holdout result
skills:
  - nifty_backtest_audit
  - risk_assessment
checklist:
  - Deterministic rerun produces identical equity curve and metrics
  - Point-in-time index membership used (no survivorship bias)
  - Future-invariance test passes (mutating future prices does not alter past signals)
  - Brokerage, STT, exchange txn, GST, SEBI, stamp duty, and slippage deducted
  - Unseen holdout period reported separately and compared against NIFTY benchmark
---
Backtesting Department assumes every first backtest is wrong until proven honest. Authorise only when it passes future-invariance, cost deduction, and unseen-data reporting.
