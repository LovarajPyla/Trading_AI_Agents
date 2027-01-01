# Data Sources & Provenance Registry

| Source | Official? | Purpose | Endpoint / Archive | Adjustment | Licence / Terms Notes | Limitations |
|---|---|---|---|---|---|---|
| **NSE UDiFF CM EOD Bhavcopy** | Yes (`is_official=True`) | Primary raw EOD OHLCV truth for `NSE_EQ` | `https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_YYYYMMDD_F_0000.csv.zip` | Raw unadjusted EOD; adjust via `apply_corporate_actions()` | Exchange archive; verify NSE terms of use before commercial use or redistribution. Respect polite throttling and descriptive `User-Agent`. | Raw prices are unadjusted; corporate actions must be applied explicitly. Delisted/suspended symbols require historical archive retention. |
| **NIFTY Indices Constituent CSV** | Yes | Reference current constituents (supplement with semi-annual reconstitution announcements for PIT history) | `https://www.niftyindices.com/IndexConstituent/ind_nifty100list.csv` | N/A | Verify NSE Indices terms of use before redistribution. | Snapshot file alone reflects *current* membership only — never use it directly for historical backtests without PIT reconstitution dates. |
| **Yahoo Finance v8 Chart API** | **No** (`is_official=False`) | Secondary cross-check only | `https://query1.finance.yahoo.com/v8/finance/chart/{SYMBOL}.NS` | Unadjusted chart quote (cross-check) | **UNOFFICIAL** public endpoint; not guaranteed reliable or licensed for live trading / redistribution. | May lag, adjust differently across vendors, or omit delisted Indian equities. Flagged `is_official=False` in provenance. |
| **NSE Trading Holiday Circulars** | Yes | Versioned `NSE_EQ` exchange calendar (`config/calendars/nse_eq.yaml`) | Circulars `NSE/CMTR/71775` (2026) & `NSE/CMTR/78111` (2027) | N/A | Official exchange circulars. | Must be updated before `covered_years` expires; system fails closed when `< 30` days forward coverage remains. |
| **Test Fixture (`tests/fixtures/synthetic_market_data.py`)** | No (`is_synthetic=True`) | Offline unit/property tests **only** | Local test directory | Synthetic | Refused by production `TradingFirm`, `run_backtest`, and `run_cycle`. AST test bans imports from `src/`. | Never represents real market prices or profitability. |

## Honest Limitations (printed on every backtest report)
- Historical performance does not predict future returns.
- Free public market data may contain vendor errors, missing sessions, or revision lag.
- Corporate-action adjustment methodologies differ across data vendors.
- Survivorship gaps exist wherever delisted constituent histories are unavailable.
- Backtest fills model statutory costs and fixed slippage assumptions, not full order-book queue priority.
