"""Mocked-HTTP unit tests for funding_collector fetchers.

Run with:
    cd artifacts/oss_funding_collector
    python -m unittest discover tests -v

These tests pin the unit semantics of each fetcher's normalization, so that
future refactors can't silently re-introduce the kinds of bugs we've fixed
historically:
  - Kraken fundingRate as USD-per-contract (must divide by mark)
  - Kraken / KuCoin / BitMEX XBT → BTC normalization
  - OKX volCcy24h × last_price for USD volume
  - BTSE volume × contractSize for base coin units
  - Coinbase International predicted_funding from quote object
"""
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

# Force a fresh test DB before importing
_TEST_DB = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_TEST_DB.close()
os.environ["FUNDING_COLLECTOR_DB"] = _TEST_DB.name

from funding_collector import collector  # noqa: E402


def _mock_response(json_data, status=200):
    m = MagicMock()
    m.status_code = status
    m.json.return_value = json_data
    m.raise_for_status = MagicMock()
    return m


class TestPublicAPI(unittest.TestCase):
    def test_all_20_exchanges_registered(self):
        from funding_collector import EXCHANGES
        self.assertEqual(len(EXCHANGES), 20)
        for ex in (
            "binance", "bybit", "okx", "bitget", "mexc", "hyperliquid",
            "gateio", "dydx", "bitfinex", "kraken", "bingx", "bitmex",
            "kucoin", "htx", "phemex", "btse", "coinbase_intx", "deribit",
            "whitebit", "backpack",
        ):
            self.assertIn(ex, EXCHANGES, f"missing {ex} in EXCHANGES")

    def test_fetch_functions_exported(self):
        import funding_collector
        for ex in (
            "binance", "bybit", "okx", "bitget", "mexc", "hyperliquid",
            "gateio", "dydx", "bitfinex", "kraken", "bingx", "bitmex",
            "kucoin", "htx", "phemex", "btse", "coinbase_intx", "deribit",
            "whitebit", "backpack",
        ):
            self.assertTrue(
                hasattr(funding_collector, f"fetch_{ex}"),
                f"fetch_{ex} not exported from package",
            )

    def test_version_is_recent(self):
        from funding_collector import __version__
        # Major version 0, minor version >= 4 (added 17th exchange)
        parts = __version__.split(".")
        self.assertEqual(parts[0], "0")
        self.assertGreaterEqual(int(parts[1]), 4)


class TestBinanceFetch(unittest.TestCase):
    @patch("funding_collector.collector.requests.get")
    def test_binance_basic(self, mock_get):
        premium = [
            {"symbol": "BTCUSDT", "lastFundingRate": "0.0001",
             "markPrice": "70000.0", "nextFundingTime": 1700000000000},
            {"symbol": "ETHUSDT", "lastFundingRate": "-0.00005",
             "markPrice": "3500.0", "nextFundingTime": 1700000000000},
            {"symbol": "BTCUSD", "lastFundingRate": "0.0",
             "markPrice": "70000", "nextFundingTime": 0},  # filtered (not USDT)
        ]
        ticker = [
            {"symbol": "BTCUSDT", "quoteVolume": "1000000000"},
            {"symbol": "ETHUSDT", "quoteVolume": "500000000"},
        ]
        funding_info = [{"symbol": "BTCUSDT", "fundingIntervalHours": 8}]
        collector._BINANCE_FUNDING_INTERVALS = {}
        mock_get.side_effect = lambda url, **kw: _mock_response(
            premium if "premiumIndex" in url
            else ticker if "ticker/24hr" in url
            else funding_info
        )
        rows = collector.fetch_binance()
        self.assertEqual(len(rows), 2)
        bases = {r["base"] for r in rows}
        self.assertEqual(bases, {"BTC", "ETH"})


class TestKrakenNormalization(unittest.TestCase):
    """Pins the bug fixes that caught us once."""

    @patch("funding_collector.collector.requests.get")
    def test_kraken_funding_rate_divided_by_mark(self, mock_get):
        # Raw fundingRate=7.0 (USD per contract), markPrice=70000 → 0.0001 decimal
        data = {"result": "success", "tickers": [
            {"symbol": "PF_XBTUSD", "markPrice": 70000, "fundingRate": 7.0,
             "volumeQuote": 100_000_000, "suspended": False},
        ]}
        mock_get.return_value = _mock_response(data)
        rows = collector.fetch_kraken()
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["funding_rate"], 0.0001, places=8)

    @patch("funding_collector.collector.requests.get")
    def test_kraken_xbt_normalized_to_btc(self, mock_get):
        data = {"result": "success", "tickers": [
            {"symbol": "PF_XBTUSD", "markPrice": 70000, "fundingRate": 0.07,
             "volumeQuote": 100_000_000, "suspended": False},
        ]}
        mock_get.return_value = _mock_response(data)
        rows = collector.fetch_kraken()
        self.assertEqual(rows[0]["base"], "BTC")
        self.assertEqual(rows[0]["symbol"], "BTCUSDT")


class TestBitMEXNormalization(unittest.TestCase):
    @patch("funding_collector.collector.requests.get")
    def test_bitmex_xbt_normalized_to_btc(self, mock_get):
        # BitMEX uses XBTUSDT for the Bitcoin perp; we must normalize to BTCUSDT
        # so it appears in cross-venue BTC views.
        data = [
            {"symbol": "XBTUSDT", "typ": "FFWCSX", "quoteCurrency": "USDT",
             "fundingRate": 0.0001, "markPrice": 70000,
             "foreignNotional24h": 1_000_000_000,
             "fundingTimestamp": "2026-04-08T08:00:00.000Z"},
            {"symbol": "ETHUSDT", "typ": "FFWCSX", "quoteCurrency": "USDT",
             "fundingRate": -0.00005, "markPrice": 3500,
             "foreignNotional24h": 500_000_000,
             "fundingTimestamp": "2026-04-08T08:00:00.000Z"},
        ]
        mock_get.return_value = _mock_response(data)
        rows = collector.fetch_bitmex()
        self.assertEqual(len(rows), 2)
        symbols = {r["symbol"] for r in rows}
        self.assertEqual(symbols, {"BTCUSDT", "ETHUSDT"})
        btc = next(r for r in rows if r["symbol"] == "BTCUSDT")
        self.assertEqual(btc["base"], "BTC")


class TestBackpackFetch(unittest.TestCase):
    @patch("funding_collector.collector.requests.get")
    def test_backpack_basic(self, mock_get):
        marks = [
            {"symbol": "BTC_USDC_PERP", "fundingRate": "0.00001",
             "markPrice": "70000", "indexPrice": "70010",
             "nextFundingTimestamp": 1775682000000},
        ]
        tickers = [
            {"symbol": "BTC_USDC_PERP", "quoteVolume": "1500000000"},
        ]
        def side(url, **kw):
            if "markPrices" in url:
                return _mock_response(marks)
            if "tickers" in url:
                return _mock_response(tickers)
            return _mock_response([])
        mock_get.side_effect = side
        rows = collector.fetch_backpack()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["base"], "BTC")
        self.assertEqual(rows[0]["funding_interval_hours"], 1)
        self.assertEqual(rows[0]["volume_24h_usd"], 1_500_000_000)


class TestWhiteBitFetch(unittest.TestCase):
    @patch("funding_collector.collector.requests.get")
    def test_whitebit_basic(self, mock_get):
        data = {"success": True, "result": [
            {"ticker_id": "BTC_PERP", "stock_currency": "BTC", "money_currency": "USDT",
             "product_type": "Perpetual", "funding_rate": "-0.00004",
             "last_price": "70000", "money_volume": "2340000000",
             "funding_interval_minutes": 480},
        ]}
        mock_get.return_value = _mock_response(data)
        rows = collector.fetch_whitebit()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["base"], "BTC")
        self.assertEqual(rows[0]["funding_interval_hours"], 8)


class TestDeribitFetch(unittest.TestCase):
    @patch("funding_collector.collector.requests.get")
    def test_deribit_basic(self, mock_get):
        data = {"result": [
            {"instrument_name": "BTC_USDC-PERPETUAL", "base_currency": "BTC",
             "mark_price": 70000, "funding_8h": 0.00012, "volume_usd": 50_000_000},
            {"instrument_name": "ETH_USDC-PERPETUAL", "base_currency": "ETH",
             "mark_price": 3500, "funding_8h": -0.00005, "volume_usd": 20_000_000},
        ]}
        mock_get.return_value = _mock_response(data)
        rows = collector.fetch_deribit()
        self.assertEqual(len(rows), 2)
        btc = next(r for r in rows if r["base"] == "BTC")
        self.assertEqual(btc["symbol"], "BTCUSDT")
        self.assertEqual(btc["funding_interval_hours"], 8)


class TestCoinbaseIntxFetch(unittest.TestCase):
    @patch("funding_collector.collector.requests.get")
    def test_coinbase_intx_basic(self, mock_get):
        data = [
            {"symbol": "BTC-PERP", "type": "PERP", "trading_state": "TRADING",
             "notional_24hr": "1500000000", "funding_interval": "3600000000000",
             "quote": {"predicted_funding": "0.00001", "mark_price": "70000"}},
            {"symbol": "ETH-PERP", "type": "PERP", "trading_state": "TRADING",
             "notional_24hr": "800000000", "funding_interval": "3600000000000",
             "quote": {"predicted_funding": "-0.00002", "mark_price": "3500"}},
            {"symbol": "DEAD-PERP", "type": "PERP", "trading_state": "DELISTED",
             "notional_24hr": "0", "funding_interval": "3600000000000",
             "quote": {"predicted_funding": "0", "mark_price": "1"}},  # filtered
            {"symbol": "BTC-USDC", "type": "SPOT", "trading_state": "TRADING",
             "notional_24hr": "100", "funding_interval": "0",
             "quote": {"mark_price": "70000"}},  # filtered (SPOT)
        ]
        mock_get.return_value = _mock_response(data)
        rows = collector.fetch_coinbase_intx()
        self.assertEqual(len(rows), 2)
        btc = next(r for r in rows if r["base"] == "BTC")
        self.assertEqual(btc["symbol"], "BTCUSDT")
        self.assertEqual(btc["funding_interval_hours"], 1)
        self.assertEqual(btc["volume_24h_usd"], 1_500_000_000)


class TestOKXVolumeNormalization(unittest.TestCase):
    """OKX volCcy24h is in BASE coin units, not USDT. Must multiply by `last`."""

    @patch("funding_collector.collector.requests.get")
    def test_okx_tickers_multiplies_base_vol_by_last(self, mock_get):
        data = {"data": [
            {"instId": "BTC-USDT-SWAP", "volCcy24h": "138000", "last": "70000"},
            {"instId": "ETH-USDT-SWAP", "volCcy24h": "1000000", "last": "3500"},
        ]}
        mock_get.return_value = _mock_response(data)
        tickers = collector._okx_tickers()
        self.assertAlmostEqual(tickers["BTC-USDT-SWAP"]["vol_usd"], 138_000 * 70_000)
        # Sanity: must be in the multi-billion range, not k-range
        self.assertGreater(tickers["BTC-USDT-SWAP"]["vol_usd"], 1e9)


class TestBTSEContractSize(unittest.TestCase):
    """BTSE 'volume' is number of contracts; multiply by contractSize for base units."""

    @patch("funding_collector.collector.requests.get")
    def test_btse_applies_contract_size(self, mock_get):
        # contractSize=0.001 (typical micro-contract). 1M contracts × 0.001 = 1000 BTC
        data = [
            {"symbol": "BTC-PERPPFC", "base": "BTC", "quote": "USD", "active": True,
             "fundingRate": 0.0001, "last": 70000, "volume": 1_000_000,
             "contractSize": 0.001},
        ]
        mock_get.return_value = _mock_response(data)
        rows = collector.fetch_btse()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["volume_24h_usd"], 70_000_000)


class TestKuCoinXBT(unittest.TestCase):
    @patch("funding_collector.collector.requests.get")
    def test_kucoin_xbt_normalized_to_btc(self, mock_get):
        data = {"data": [
            {"symbol": "XBTUSDTM", "quoteCurrency": "USDT", "status": "Open",
             "fundingFeeRate": 0.0001, "markPrice": 70000,
             "turnoverOf24h": 1_000_000_000, "fundingRateGranularity": 28800000},
        ]}
        mock_get.return_value = _mock_response(data)
        rows = collector.fetch_kucoin()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["base"], "BTC")
        self.assertEqual(rows[0]["symbol"], "BTCUSDT")


if __name__ == "__main__":
    unittest.main()
