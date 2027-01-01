# Broker Order Status & Eventual-Consistency Contract

**Applies to**: Every implementation of `BrokerPort` (paper and future live brokers).  
**Executable contract suite**: [`tests/test_broker_status_contract.py`](../tests/test_broker_status_contract.py)

## 1. Authoritative Lookup Interface

Every broker adapter must implement an **uncapped** direct lookup by client `order_id`:

```python
def get_order_status(self, order_id: str) -> BrokerOrderLookupResult
```

It must **not** rely on a capped recent-fills list (e.g., `limit=500`), because high-frequency or multi-day recovery would falsely miss older fills and risk duplicate submissions.

## 2. Status Semantics & Recovery Guarantees

| BrokerStatus | Meaning | Recovery Action on `CLAIMED` / `IN_FLIGHT` / `UNKNOWN_EXECUTION` |
|---|---|---|
| `FILLED` (with `Fill`) | Authoritative exchange/broker fill confirmed | Transition idempotency → `EXECUTED`, approval → `EXECUTED` (attach `Fill`). |
| `REJECTED` | Authoritative terminal broker/RMS rejection | Transition idempotency → `CONFIRMED_REJECTED`, approval → `BLOCKED`. |
| `WORKING` | Accepted and open / pending fill | **Stay `UNKNOWN_EXECUTION`**. Never release or retry. |
| `UNAVAILABLE` | Timeout, HTTP 5xx, rate limit, or lookup error | **Stay `UNKNOWN_EXECUTION`**. Never release or retry. |
| `NOT_FOUND` (post-submission) | Order ID not currently visible on lookup API | **Stay `UNKNOWN_EXECUTION`**. On eventually-consistent live brokers, read-replica lag or exchange ack delay can hide a live order. |
| `NOT_FOUND` (pre-claim `APPROVED`) | No `order_idempotency` claim row ever existed AND approval never entered `IN_FLIGHT` | Transition approval → `BLOCKED` (`PRE_CLAIM_ABORTED`). Never auto-retry; fresh owner approval required. |

## 3. Broker Truth vs. Owner Override

- `CONFIRMED_NOT_SUBMITTED` is restricted strictly to pre-submission `CLAIMED` rows (`WHERE status = 'CLAIMED'`). Calling it on `IN_FLIGHT` or `UNKNOWN_EXECUTION` fails closed with `ValueError`.
- If an operator manually resolves an `UNKNOWN_EXECUTION` row after out-of-band verification (e.g., broker portal / phone desk), `OrderGate.owner_resolve_unknown()` MUST record:
  - `status = 'OWNER_OVERRIDDEN_NOT_FILLED'` (never `CONFIRMED_NOT_SUBMITTED`)
  - `resolution_kind = 'OWNER_OVERRIDE'` (never misrepresented as broker-verified truth)
  - Existing `broker_status` left untouched (never rewritten to `'NOT_FOUND'`)
  - Non-empty `evidence_ref`, non-empty verifiable `evidence_payload`, internally computed SHA-256 `evidence_hash` (caller hashes are never trusted and mismatched/malformed hashes are rejected), persisted `evidence_content` + `evidence_hash_alg='sha256'`, `resolved_by`, `resolved_at`, and `reason`
  - Signed audit event `owner_overrode_unknown_order` with `broker_verified: false`, committed atomically with the override in ONE SQLite `BEGIN IMMEDIATE` transaction (or via durable `audit_outbox` for separate audit backends)
  - Terminal states (`EXECUTED`, `CONFIRMED_REJECTED`, `CONFIRMED_NOT_SUBMITTED`, `OWNER_OVERRIDDEN_NOT_FILLED`) are protected by conditional compare-and-swap (`rowcount == 1`) so stale recovery results can never overwrite them
- The original `idempotency_key` remains permanently blocked (`exists(key) == True`). Any replacement order requires a new `order_id`, new `idempotency_key`, and a fresh signed owner approval.

## 4. Eventual-Consistency & Live Enablement Checklist

Before any live broker adapter is enabled for real capital, it must document and pass contract tests proving:

1. **Client order ID idempotency**: Broker accepts our `order_id` / tag and deduplicates retries on its side where supported.
2. **Eventual-consistency window**: Documented worst-case lag between order acceptance, `get_order_status()` visibility, and trade-book settlement.
3. **Post-accept network drop recovery**: `tests/test_broker_status_contract.py` passes for `NOT_FOUND -> WORKING -> UNAVAILABLE -> FILLED` without creating duplicate orders or losing fill state across restarts.
4. **Migration safety**: Any unique constraints on historical fill tables detect and fail closed with actionable diagnostics if duplicate `order_id` rows exist.
5. **No auto-retry**: No retry loop wraps `broker.place_order()` on ambiguous network/timeout exceptions.
