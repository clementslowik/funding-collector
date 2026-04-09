# Changelog

All notable changes to `funding_collector` will be documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
## [0.4.3] — 2026-04-08

### Added
- **20th exchange: Backpack Exchange** (~76 USDC perps, 1h funding interval).
  Two bulk calls: /api/v1/markPrices + /api/v1/tickers.
- 1 collector unit test for fetch_backpack. tests/ now ships 14 tests.
- CI verification step bumped to 20 exchanges.

## [0.4.2] — 2026-04-08

### Added
- **19th exchange: WhiteBit** USDT perpetuals (~294 markets via single bulk
  call to `/api/v4/public/futures`, per-symbol funding interval in minutes).
- 1 collector unit test for fetch_whitebit. tests/ now ships 13 tests.
- CI verification step bumped to 19 exchanges.

## [0.4.1] — 2026-04-08

### Added
- **18th exchange: Deribit USDC perpetuals** (~18 markets via single bulk call
  to `/api/v2/public/get_book_summary_by_currency`, 8h funding via `funding_8h`).
- 1 collector unit test for fetch_deribit. tests/ now ships 12 tests.
- CI verification step bumped to 18 exchanges.

## [0.4.0] — 2026-04-08

### Added
- **17th exchange: Coinbase International Exchange** (~171 active perp markets,
  all 1h funding interval, USDC-quoted, normalized to USDT symbol form). Single
  bulk call to `/api/v1/instruments`. Note: rate exposed in bulk is
  `predicted_funding` (next-period prediction), not last paid rate. Live BTC
  volume $3.7B fits naturally between gateio and bitget on the leaderboard.

### Fixed
- **BitMEX XBT→BTC normalization** (was missing). BitMEX uses XBTUSDT for the
  Bitcoin perp; the fetcher now normalizes the base to BTC and the symbol to
  BTCUSDT, so BitMEX BTC volume now appears in cross-venue BTC views.

## [0.3.0] — 2026-04-08

### Added
- 7 new exchanges integrated in rapid succession:
  - Bitfinex (~56 USDT perps via 3 bulk calls)
  - Kraken Futures (~321 perp markets, 1h funding interval, USD-per-contract normalized)
  - BingX (~589 perps via 2 bulk calls)
  - BitMEX (~45 USDT-quoted perps via filtered active instruments)
  - KuCoin Futures (~561 perps via single bulk call, XBT→BTC normalize)
  - HTX/Huobi (~219 perps via 2 bulk calls — funding rate + market detail)
  - Phemex (~507 perps via single bulk call, with stock-ticker filter)
- Total coverage now ~6090 USDT perp symbols across 15 venues.
- Tests: 6 new mocked-HTTP test cases for the new exchanges (test_collector.py grew from 11 to 17 tests).

### Fixed
- **Critical Kraken normalization**: their `fundingRate` field is in USD per contract per period, NOT a decimal rate. Now divided by `markPrice` to yield a comparable decimal. ETH funding fix: from a nonsensical 1893% APY display down to a sane ~7% APY.
- Kraken `XBT` ticker normalized to `BTC` for cross-exchange consistency.


## [0.2.0] — 2026-04-07 (later in the day)

### Added
- Bitget USDT-margined futures collector (~537 symbols, 2 bulk calls).
- MEXC USDT-perpetual futures collector (~762 symbols, 2 bulk calls).
- Hyperliquid perpetuals collector (~229 symbols, 1 POST call, hourly funding).
- Gate.io USDT futures collector (~642 symbols, with delisting filter).
- dYdX v4 perpetual markets collector (~124 active markets, hourly funding).
- API key management functions: `create_api_key`, `get_api_key`, `revoke_api_key`,
  `list_api_keys`, `touch_api_key`, `increment_api_usage`.
- Alerts table and CRUD functions: `create_alert`, `list_alerts_for_key`,
  `list_active_alerts`, `update_alert_triggered`, `delete_alert`.
- TIERS constant with three default tiers (free, trader, pro) and per-tier
  rate limits and history caps.
- 27 unit tests across `db.py` (17) and `collector.py` (10 mocked HTTP).
- Coverage table updated to 8 exchanges, ~3800 USDT perp symbols (includes dYdX v4).
- Telegram daily summary example (`examples/telegram_daily_summary.py`).
- GitHub Actions CI with assertions on the 8 exchange exports + TIERS constant.

### Changed
- `latest_per_symbol` now uses a more efficient JOIN against the latest-per-key
  subquery instead of a window function.

### Notes
- The package can now serve as the data layer for both a public scanner (the
  Funding Finder hosted service) and any self-hosted analytics workflow.
- Async variant of the collector is still on the roadmap.

## [0.1.0] — 2026-04-07

Initial release.

### Added
- Binance USDT-M futures funding-rate collector (~670 symbols).
  - Single bulk call to `/fapi/v1/premiumIndex` for current rates + mark prices.
  - `/fapi/v1/ticker/24hr` for 24h volume.
  - `/fapi/v1/fundingInfo` for per-symbol funding interval (correctly handles 4h and 1h symbols).
- Bybit V5 linear funding-rate collector (~544 symbols).
  - Single bulk call to `/v5/market/tickers?category=linear` for rates + volume + mark prices.
  - `/v5/market/instruments-info` (paginated) for per-symbol funding interval.
- OKX SWAP funding-rate collector (~285 symbols).
  - Bulk `/api/v5/market/tickers?instType=SWAP` for volume + mark prices.
  - Per-instrument `/api/v5/public/funding-rate` calls parallelized with 8 worker threads.
- Bitget USDT-margined futures collector (~537 symbols).
  - Single bulk `/api/v2/mix/market/tickers` for rates + volume + mark prices.
  - `/api/v2/mix/market/current-fund-rate` for per-symbol funding interval.
- MEXC USDT-perpetual futures collector (~762 symbols).
  - Single bulk `/api/v1/contract/funding_rate` and `/api/v1/contract/ticker`.
- Normalized SQLite schema (`funding_rates` table) with composite primary key
  `(exchange, symbol, fetched_at)` so the collector also serves as a rolling
  history.
- WAL journal mode + NORMAL synchronous for write throughput.
- Configurable DB path via `FUNDING_COLLECTOR_DB` env var or `set_db_path()`.
- CLI entry point `funding-collector --exchanges X,Y,Z --loop 300`.
- MIT license.
