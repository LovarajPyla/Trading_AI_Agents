---
name: execution_review
description: Pre-trade and post-trade review of order requests, duplicates, price sanity, slippage, and broker reconciliation.
department: execution
---
## Method
1. Check idempotency keys / duplicate orders for the rebalance date.
2. Validate order prices against last traded price within allowed deviation band.
3. Confirm notional sizes satisfy Order Gate limits before sending to Owner approval queue.
4. Post-trade: reconcile internal ledger vs broker positions & cash, reporting expected vs actual fill slippage.
