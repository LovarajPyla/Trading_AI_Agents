# Adding a New Market

The firm uses a hexagonal `MarketProfile` abstraction (`domain/market_profile.py`) so adding a new exchange or country requires **zero changes inside `domain/`**.

## Step-by-Step Checklist

1. **Market Profile YAML** (`config/markets/<market_id>.yaml`)
   - Set `market_id`, 2-letter ISO `country`, 3-letter ISO `currency`, IANA `timezone`.
   - Set `session_open_local`, `session_close_local`, `tick_size`, `lot_size`, `settlement_cycle`.
   - Configure `price_band_rule` (`daily_pct`, `luld`, or `none`) with regulatory source citation.
   - Set `benchmark_index_id`, `constituent_source`, `data_providers`, `broker_bindings`, `max_orders_per_second`, `tax_notes`, and `regulatory_notes`.
2. **Exchange Calendar YAML** (`config/calendars/<market_id>.yaml`)
   - Source official exchange holidays and early-close sessions; record `source`, `retrieved_at`, and `covered_years`.
   - Verify at least 30-day forward coverage (`CalendarCoverageError` fails closed otherwise).
3. **Dated Cost & Tax Schedule**
   - Add non-overlapping `effective_from` / `effective_to` schedules in exact `Decimal` strings citing current statutory circulars.
4. **Data Adapters** (implement `ports/market_data.py`)
   - Primary `PriceHistoryPort` returning exact `Decimal` `OhlcvBar` rows plus `DataProvenance` (`is_official=True`, `is_synthetic=False`).
   - Secondary cross-check source and tolerance threshold (`cross_validate_price_sources`).
   - `CorporateActionsPort` (splits, bonuses, dividends, mergers, demergers, symbol changes).
   - `IndexConstituentsPort` providing point-in-time intervals (never today's constituents for past dates).
5. **Broker & Reconciliation Adapters**
   - Implement `BrokerPort` and `ReconciliationPort` for the new exchange/broker (paper adapter first; live requires owner go-live checklist).
6. **Contract Tests**
   - Add the new profile to `test_multi_market_profiles_*` ensuring `validate_market_profile()` and `load_market_calendar()` pass with matching `market_id` and `timezone`.
