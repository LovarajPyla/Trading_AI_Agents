---
name: nifty_backtest_audit
description: Audit a backtest for look-ahead bias, survivorship bias, Indian cash equity costs, and unseen holdout integrity.
department: backtest
---
## Audit Checks
1. **Determinism**: Running twice with identical inputs gives identical metrics to 1e-9.
2. **Future-invariance**: Perturb prices after date T and verify every signal and target weight on or before date T is unchanged.
3. **Survivorship**: Verify constituents are filtered strictly by historical `[start_date, end_date]` membership.
4. **Costs**: Deduct STT (0.1% delivery buy+sell), NSE txn charge, SEBI fee, stamp duty (0.015% buy), 18% GST, and slippage.
5. **Unseen holdout**: Report in-sample and single-use unseen holdout separately vs NIFTY index benchmark.
