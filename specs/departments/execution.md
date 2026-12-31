---
name: execution
label: Execution Department
purpose: Turn approved target weights into vetted order requests for the deterministic Order Gate, reconcile fills, and review slippage.
inputs:
  - Approved backtest signal & target portfolio
  - Current broker positions & cash
  - Deterministic risk limits and kill switch status
outputs:
  - Order requests submitted to Owner approval queue / Order Gate
  - Reconciliation and slippage report
skills:
  - execution_review
  - risk_assessment
checklist:
  - No duplicate orders generated for the same rebalance window
  - Every order satisfies position cap (<=10%), risk per trade (<=0.5%), and price sanity checks
  - Kill switch is confirmed DISARMED before proposing orders
  - Daily position reconciliation matches paper broker ledger with zero unexplained mismatch
  - Every order enters the Owner Approval Queue with reason and numbered sources
---
Live execution is deterministic code. Execution agents review plans before market open and fills after close — never inside each order.
