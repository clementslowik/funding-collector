"""Funding rate collector. Polls public exchange APIs and stores rates in SQLite.

Sources (all free, public, no auth):
- Binance USDT-M futures: GET /fapi/v1/premiumIndex (all symbols in one call)
- Bybit V5 linear:        GET /v5/market/tickers?category=linear
- OKX SWAP:               GET /api/v5/public/funding-rate-history (per symbol — skipped in MVP)
                          GET /api/v5/public/instruments?instType=SWAP

Run as a one-shot:    python collector.py
Run as a daemon loop: python collector.py --loop 300
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from typing import Iterable

import requests

from .db import init_db, insert_rates, migrate_add_volume_column, stats

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("collector")

UA = "FundingFinder/0.1 (+https://fundingfinder.example)"
TIMEOUT = 15

# ----- Symbol filtering -----
# We focus on USDT-quoted perpetuals — the dominant funding-arb universe.
def _is_usdt_perp(symbol: str) -> bool:
    return symbol.endswith("USDT")

def _base_from_usdt(symbol: str) -> str:
    return symbol[:-4] if symbol.endswith("USDT") else symbol


# ----- Binance -----
def _binance_volumes() -> dict[str, float]:
    """Returns {symbol: quoteVolume24h_usd}."""
    r = requests.get("https://fapi.binance.com/fapi/v1/ticker/24hr",
                     timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    out = {}
    for item in r.json():
        try:
            out[item["symbol"]] = float(item.get("quoteVolume", 0))
        except (TypeError, ValueError, KeyError):
            continue
    return out


_BINANCE_FUNDING_INTERVALS: dict[str, int] = {}


def _binance_funding_intervals() -> dict[str, int]:
    """Returns {symbol: fundingIntervalHours}. Cached process-wide because it changes rarely."""
    global _BINANCE_FUNDING_INTERVALS
    if _BINANCE_FUNDING_INTERVALS:
        return _BINANCE_FUNDING_INTERVALS
    try:
        r = requests.get("https://fapi.binance.com/fapi/v1/fundingInfo",
                         timeout=TIMEOUT, headers={"User-Agent": UA})
        r.raise_for_status()
        out = {}
        for item in r.json():
            sym = item.get("symbol", "")
            try:
                hours = int(item.get("fundingIntervalHours", 8))
            except (TypeError, ValueError):
                hours = 8
            if sym:
                out[sym] = hours
        _BINANCE_FUNDING_INTERVALS = out
        log.info("binance: cached %d non-default funding intervals", len(out))
        return out
    except Exception as e:
        log.warning("binance fundingInfo fetch failed (will assume 8h): %s", e)
        return {}


def fetch_binance() -> list[dict]:
    """Returns one row per symbol with current funding rate, mark price, next funding time, 24h volume."""
    url = "https://fapi.binance.com/fapi/v1/premiumIndex"
    r = requests.get(url, timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    data = r.json()
    try:
        volumes = _binance_volumes()
    except Exception as e:
        log.warning("binance volume fetch failed: %s", e)
        volumes = {}
    intervals = _binance_funding_intervals()  # cached
    now = int(time.time())
    out = []
    for item in data:
        sym = item.get("symbol", "")
        if not _is_usdt_perp(sym):
            continue
        try:
            rate = float(item.get("lastFundingRate", 0))
            mark = float(item.get("markPrice", 0))
            next_t = int(item.get("nextFundingTime", 0)) // 1000
        except (TypeError, ValueError):
            continue
        if mark <= 0:
            continue
        out.append({
            "exchange": "binance",
            "symbol": sym,
            "base": _base_from_usdt(sym),
            "funding_rate": rate,
            "funding_interval_hours": intervals.get(sym, 8),
            "next_funding_time": next_t,
            "mark_price": mark,
            "volume_24h_usd": volumes.get(sym, 0.0),
            "fetched_at": now,
        })
    log.info("binance: %d USDT perp symbols (with volumes: %d)", len(out), sum(1 for x in out if x["volume_24h_usd"] > 0))
    return out


# ----- Bybit -----
_BYBIT_FUNDING_INTERVALS: dict[str, int] = {}


def _bybit_funding_intervals() -> dict[str, int]:
    """Returns {symbol: fundingIntervalHours}. Bybit returns it in minutes via instruments-info."""
    global _BYBIT_FUNDING_INTERVALS
    if _BYBIT_FUNDING_INTERVALS:
        return _BYBIT_FUNDING_INTERVALS
    try:
        out = {}
        cursor = ""
        for _ in range(20):  # safety: max 20 pages
            params = {"category": "linear", "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            r = requests.get("https://api.bybit.com/v5/market/instruments-info",
                             params=params, timeout=TIMEOUT, headers={"User-Agent": UA})
            r.raise_for_status()
            data = r.json()
            if data.get("retCode") != 0:
                break
            result = data.get("result", {}) or {}
            for item in result.get("list", []) or []:
                sym = item.get("symbol", "")
                try:
                    minutes = int(item.get("fundingInterval", 480))  # default 8h = 480 min
                except (TypeError, ValueError):
                    minutes = 480
                if sym:
                    out[sym] = max(1, minutes // 60)
            cursor = result.get("nextPageCursor", "")
            if not cursor:
                break
        _BYBIT_FUNDING_INTERVALS = out
        log.info("bybit: cached %d funding intervals", len(out))
        return out
    except Exception as e:
        log.warning("bybit instruments-info fetch failed (will assume 8h): %s", e)
        return {}


def fetch_bybit() -> list[dict]:
    url = "https://api.bybit.com/v5/market/tickers"
    r = requests.get(url, params={"category": "linear"}, timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    data = r.json()
    if data.get("retCode") != 0:
        raise RuntimeError(f"bybit error: {data}")
    rows = data.get("result", {}).get("list", []) or []
    intervals = _bybit_funding_intervals()
    now = int(time.time())
    out = []
    for item in rows:
        sym = item.get("symbol", "")
        if not _is_usdt_perp(sym):
            continue
        try:
            rate_raw = item.get("fundingRate", "")
            mark_raw = item.get("markPrice", "")
            next_t_raw = item.get("nextFundingTime", "0")
            turnover_raw = item.get("turnover24h", "0")  # USD-equivalent volume
            if rate_raw in (None, ""):
                continue
            rate = float(rate_raw)
            mark = float(mark_raw) if mark_raw not in (None, "") else 0.0
            next_t = int(next_t_raw) // 1000 if next_t_raw not in (None, "") else 0
            volume = float(turnover_raw) if turnover_raw not in (None, "") else 0.0
        except (TypeError, ValueError):
            continue
        if mark <= 0:
            continue
        out.append({
            "exchange": "bybit",
            "symbol": sym,
            "base": _base_from_usdt(sym),
            "funding_rate": rate,
            "funding_interval_hours": intervals.get(sym, 8),
            "next_funding_time": next_t,
            "mark_price": mark,
            "volume_24h_usd": volume,
            "fetched_at": now,
        })
    log.info("bybit: %d USDT perp symbols", len(out))
    return out


# ----- dYdX v4 -----
def fetch_dydx() -> list[dict]:
    """dYdX v4 perpetuals via the public Indexer API.

    Single call to /v4/perpetualMarkets returns all active perp markets with
    nextFundingRate, oraclePrice, volume24H. Funding interval is 1 hour on dYdX v4.
    Markets are USD-margined (BTC-USD format) but we normalize to BTCUSDT for
    consistency with the rest of the universe — they're economically equivalent
    for arbitrage purposes.
    """
    r = requests.get("https://indexer.dydx.trade/v4/perpetualMarkets",
                     timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    markets = r.json().get("markets", {}) or {}
    now = int(time.time())
    out = []
    for ticker, m in markets.items():
        if m.get("status") != "ACTIVE":
            continue
        if not ticker.endswith("-USD"):
            continue
        base = ticker[:-4]  # strip "-USD"
        try:
            rate = float(m.get("nextFundingRate", 0))
            mark = float(m.get("oraclePrice", 0) or 0)
            vol = float(m.get("volume24H", 0) or 0)
        except (TypeError, ValueError):
            continue
        if mark <= 0:
            continue
        out.append({
            "exchange": "dydx",
            "symbol": f"{base}USDT",
            "base": base,
            "funding_rate": rate,
            "funding_interval_hours": 1,  # dYdX v4 settles hourly
            "next_funding_time": 0,
            "mark_price": mark,
            "volume_24h_usd": vol,
            "fetched_at": now,
        })
    log.info("dydx: %d active perp markets", len(out))
    return out


# ----- BTSE -----
def fetch_btse() -> list[dict]:
    """BTSE perpetual futures.

    Single bulk call to /futures/api/v2.1/market_summary returns all markets.
    Filter to perpetuals (symbol ending in 'PFC' for Perpetual Futures Contract).
    Volume in `volume` field is in base coin units; multiply by `last` for USD.
    Funding interval is 8h on BTSE.

    Symbol format: 'BTC-PERPPFC' or similar variants — base is in the `base` field.
    """
    r = requests.get("https://api.btse.com/futures/api/v2.1/market_summary",
                     timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):
        return []
    now = int(time.time())
    out = []
    for m in data:
        sym = m.get("symbol", "")
        if not sym.endswith("PFC"):
            continue
        if not m.get("active"):
            continue
        base = m.get("base", "")
        if not base or len(base) > 12:
            continue
        try:
            rate = float(m.get("fundingRate", 0) or 0)
            mark = float(m.get("last", 0) or 0)
            # BTSE 'volume' is in number of contracts, contractSize is the base coin
            # multiplier per contract. So notional_base = volume * contractSize.
            vol_contracts = float(m.get("volume", 0) or 0)
            contract_size = float(m.get("contractSize", 1) or 1)
            vol_base_units = vol_contracts * contract_size
        except (TypeError, ValueError):
            continue
        if mark <= 0:
            continue
        vol_usd = vol_base_units * mark
        out.append({
            "exchange": "btse",
            "symbol": f"{base}USDT",
            "base": base,
            "funding_rate": rate,
            "funding_interval_hours": 8,  # BTSE perps are 8h
            "next_funding_time": 0,
            "mark_price": mark,
            "volume_24h_usd": vol_usd,
            "fetched_at": now,
        })
    log.info("btse: %d active perp markets", len(out))
    return out


# ----- Coinbase International Exchange -----
def fetch_coinbase_intx() -> list[dict]:
    """Coinbase International Exchange perpetual futures.

    Single bulk call to /api/v1/instruments returns ~270 instruments. Filter
    to type=PERP and trading_state=TRADING (~170 active perps). All perps are
    USDC-quoted with 1h funding interval (3600000000000 ns).

    Symbol format: 'BTC-PERP' → base='BTC' → normalized to 'BTCUSDT'.
    Note: rate exposed in bulk is `predicted_funding` (next funding rate
    prediction), not the most recent paid rate. Cross-venue comparable but
    semantically slightly different from /history endpoints on other venues.

    Volume in `notional_24hr` is already USD-denominated.
    """
    r = requests.get("https://api.international.coinbase.com/api/v1/instruments",
                     timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):
        return []
    now = int(time.time())
    out = []
    for inst in data:
        if inst.get("type") != "PERP":
            continue
        if inst.get("trading_state") != "TRADING":
            continue
        sym = inst.get("symbol", "")
        if not sym.endswith("-PERP"):
            continue
        base = sym[:-5]  # strip "-PERP"
        if not base or len(base) > 12:
            continue
        quote = inst.get("quote", {}) or {}
        try:
            rate = float(quote.get("predicted_funding", 0) or 0)
            mark = float(quote.get("mark_price", 0) or 0)
            vol_usd = float(inst.get("notional_24hr", 0) or 0)
            interval_ns = int(inst.get("funding_interval", 3600000000000) or 3600000000000)
        except (TypeError, ValueError):
            continue
        if mark <= 0:
            continue
        interval_h = max(1, interval_ns // (3600 * 10**9))
        out.append({
            "exchange": "coinbase_intx",
            "symbol": f"{base}USDT",
            "base": base,
            "funding_rate": rate,
            "funding_interval_hours": interval_h,
            "next_funding_time": 0,
            "mark_price": mark,
            "volume_24h_usd": vol_usd,
            "fetched_at": now,
        })
    log.info("coinbase_intx: %d active perp markets", len(out))
    return out


# ----- Backpack -----
def fetch_backpack() -> list[dict]:
    """Backpack Exchange USDC-margined perpetual futures.

    Two bulk calls: /api/v1/markPrices for {symbol, fundingRate, markPrice,
    nextFundingTimestamp}, then /api/v1/tickers for quoteVolume. 1h funding
    interval. Symbol format: 'BTC_USDC_PERP' → BTC.
    """
    base_url = "https://api.backpack.exchange/api/v1"
    r1 = requests.get(f"{base_url}/markPrices",
                      timeout=TIMEOUT, headers={"User-Agent": UA})
    r1.raise_for_status()
    marks = r1.json()
    if not isinstance(marks, list):
        return []
    r2 = requests.get(f"{base_url}/tickers",
                      timeout=TIMEOUT, headers={"User-Agent": UA})
    r2.raise_for_status()
    tickers = r2.json()
    vol_by_symbol: dict[str, float] = {}
    if isinstance(tickers, list):
        for t in tickers:
            sym = t.get("symbol", "")
            try:
                vol_by_symbol[sym] = float(t.get("quoteVolume", 0) or 0)
            except (TypeError, ValueError):
                continue

    now = int(time.time())
    out = []
    for m in marks:
        sym = m.get("symbol", "")
        if not sym.endswith("_USDC_PERP"):
            continue
        base = sym[:-len("_USDC_PERP")]
        if not base or len(base) > 14:
            continue
        try:
            rate = float(m.get("fundingRate", 0) or 0)
            mark = float(m.get("markPrice", 0) or 0)
            next_t = int(m.get("nextFundingTimestamp", 0) or 0) // 1000
        except (TypeError, ValueError):
            continue
        if mark <= 0:
            continue
        out.append({
            "exchange": "backpack",
            "symbol": f"{base}USDT",
            "base": base,
            "funding_rate": rate,
            "funding_interval_hours": 1,
            "next_funding_time": next_t,
            "mark_price": mark,
            "volume_24h_usd": vol_by_symbol.get(sym, 0.0),
            "fetched_at": now,
        })
    log.info("backpack: %d USDC perp markets", len(out))
    return out


# ----- WhiteBit -----
def fetch_whitebit() -> list[dict]:
    """WhiteBit USDT-margined perpetual futures.

    Single bulk call to /api/v4/public/futures returns ~290 USDT perps with
    funding_rate, last_price, money_volume (USD), funding_interval_minutes,
    and product_type. Symbol format: 'BTC_PERP' with stock_currency='BTC'.
    """
    r = requests.get("https://whitebit.com/api/v4/public/futures",
                     timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    payload = r.json()
    if not payload.get("success"):
        return []
    data = payload.get("result", []) or []
    if not isinstance(data, list):
        return []
    now = int(time.time())
    out = []
    for m in data:
        if m.get("product_type") != "Perpetual":
            continue
        if m.get("money_currency") != "USDT":
            continue
        base = m.get("stock_currency", "")
        if not base or len(base) > 14:
            continue
        try:
            rate = float(m.get("funding_rate", 0) or 0)
            mark = float(m.get("last_price", 0) or 0)
            vol_usd = float(m.get("money_volume", 0) or 0)
            interval_min = int(m.get("funding_interval_minutes", 480) or 480)
        except (TypeError, ValueError):
            continue
        if mark <= 0:
            continue
        next_t = 0
        try:
            next_t = int(m.get("next_funding_rate_timestamp", 0) or 0) // 1000
        except (TypeError, ValueError):
            next_t = 0
        interval_h = max(1, interval_min // 60)
        out.append({
            "exchange": "whitebit",
            "symbol": f"{base}USDT",
            "base": base,
            "funding_rate": rate,
            "funding_interval_hours": interval_h,
            "next_funding_time": next_t,
            "mark_price": mark,
            "volume_24h_usd": vol_usd,
            "fetched_at": now,
        })
    log.info("whitebit: %d USDT perp markets", len(out))
    return out


# ----- Deribit -----
def fetch_deribit() -> list[dict]:
    """Deribit USDC-margined perpetual futures.

    Single bulk call to /api/v2/public/get_book_summary_by_currency?currency=USDC
    &kind=future returns all USDC perpetuals (~18) with mark_price, funding_8h,
    volume_usd, and base_currency. Funding interval is 8h on Deribit perps.

    Symbol format: 'BTC_USDC-PERPETUAL' → base_currency='BTC' → 'BTCUSDT'.
    Note: `funding_8h` is the 8-hour cumulative funding rate.
    """
    r = requests.get(
        "https://www.deribit.com/api/v2/public/get_book_summary_by_currency",
        params={"currency": "USDC", "kind": "future"},
        timeout=TIMEOUT, headers={"User-Agent": UA},
    )
    r.raise_for_status()
    data = r.json().get("result", []) or []
    if not isinstance(data, list):
        return []
    now = int(time.time())
    out = []
    for inst in data:
        name = inst.get("instrument_name", "")
        if not name.endswith("-PERPETUAL"):
            continue
        base = inst.get("base_currency", "")
        if not base or len(base) > 12:
            continue
        try:
            rate = float(inst.get("funding_8h", 0) or 0)
            mark = float(inst.get("mark_price", 0) or 0)
            vol_usd = float(inst.get("volume_usd", 0) or 0)
        except (TypeError, ValueError):
            continue
        if mark <= 0:
            continue
        out.append({
            "exchange": "deribit",
            "symbol": f"{base}USDT",
            "base": base,
            "funding_rate": rate,
            "funding_interval_hours": 8,
            "next_funding_time": 0,
            "mark_price": mark,
            "volume_24h_usd": vol_usd,
            "fetched_at": now,
        })
    log.info("deribit: %d active perp markets", len(out))
    return out


# ----- Phemex -----
def fetch_phemex() -> list[dict]:
    """Phemex USDT-margined perpetual futures.

    Single bulk call to /md/v3/ticker/24hr/all returns all USDT perp tickers
    with fundingRateRr (funding rate), markRp (mark price), turnoverRv (USD volume).
    Symbols are USDT-suffixed natively (BTCUSDT). Funding interval is 8h.
    """
    r = requests.get("https://api.phemex.com/md/v3/ticker/24hr/all",
                     timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    data = r.json()
    tickers = data.get("result", []) or []
    if not isinstance(tickers, list):
        return []
    now = int(time.time())
    out = []
    for t in tickers:
        sym = t.get("symbol", "")
        if not sym.endswith("USDT"):
            continue
        base = sym[:-4]
        if not base or len(base) > 14:
            continue
        # Skip non-crypto tickers (Phemex lists stocks like QQQUSDT, TSMUSDT)
        # Heuristic: skip if base looks like a stock ticker (3 uppercase letters that are common stock tickers)
        STOCK_TICKERS = {"QQQ", "TSM", "MSFT", "AAPL", "NVDA", "TSLA", "GOOGL", "META", "AMZN",
                         "SPY", "DIA", "IWM", "GLD", "SLV", "USO", "UVXY", "VXX", "JPM", "BAC",
                         "WMT", "DIS", "NFLX", "PLTR", "AMD", "INTC", "PYPL", "SQ", "COIN", "BABA",
                         "TWTR", "X", "F", "GE", "GM", "T", "VZ", "KO", "PEP", "MCD", "SBUX",
                         "NKE", "LMT", "RTX", "BA", "MMM", "JNJ", "PFE", "MRNA", "ABBV", "UNH",
                         "CVX", "XOM", "BP", "SHEL", "TOT"}
        if base in STOCK_TICKERS:
            continue
        try:
            rate = float(t.get("fundingRateRr", 0) or 0)
            mark = float(t.get("markRp", 0) or 0)
            vol = float(t.get("turnoverRv", 0) or 0)
        except (TypeError, ValueError):
            continue
        if mark <= 0:
            continue
        out.append({
            "exchange": "phemex",
            "symbol": sym,
            "base": base,
            "funding_rate": rate,
            "funding_interval_hours": 8,  # Phemex perps are 8h
            "next_funding_time": 0,
            "mark_price": mark,
            "volume_24h_usd": vol,
            "fetched_at": now,
        })
    log.info("phemex: %d USDT perp symbols", len(out))
    return out


# ----- HTX (Huobi) -----
def fetch_htx() -> list[dict]:
    """HTX (formerly Huobi) USDT-margined linear swap.

    Two bulk calls:
      - /linear-swap-api/v1/swap_batch_funding_rate → fundingRate per contract
      - /linear-swap-ex/market/detail/batch_merged  → close (mark) + trade_turnover (USD volume)

    Symbol format: 'BTC-USDT' → 'BTC'. HTX perps use 8h funding intervals.
    """
    base = "https://api.hbdm.com"
    # Funding rates
    r = requests.get(f"{base}/linear-swap-api/v1/swap_batch_funding_rate",
                     timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    rates = {}
    for item in r.json().get("data", []) or []:
        cc = item.get("contract_code", "")
        if cc.endswith("-USDT"):
            try:
                rates[cc] = float(item.get("funding_rate", 0))
            except (TypeError, ValueError):
                continue

    # Market details (close price + volume)
    rr = requests.get(f"{base}/linear-swap-ex/market/detail/batch_merged",
                      timeout=TIMEOUT, headers={"User-Agent": UA})
    rr.raise_for_status()
    details = {}
    for item in rr.json().get("ticks", []) or []:
        cc = item.get("contract_code", "")
        if cc.endswith("-USDT"):
            try:
                details[cc] = {
                    "close": float(item.get("close", 0) or 0),
                    "volume_usd": float(item.get("trade_turnover", 0) or 0),
                }
            except (TypeError, ValueError):
                continue

    now = int(time.time())
    out = []
    for cc, rate in rates.items():
        d = details.get(cc)
        if not d:
            continue
        if d["close"] <= 0:
            continue
        base_coin = cc[:-5]  # strip "-USDT"
        if not base_coin:
            continue
        out.append({
            "exchange": "htx",
            "symbol": f"{base_coin}USDT",
            "base": base_coin,
            "funding_rate": rate,
            "funding_interval_hours": 8,  # HTX perps are 8h
            "next_funding_time": 0,
            "mark_price": d["close"],
            "volume_24h_usd": d["volume_usd"],
            "fetched_at": now,
        })
    log.info("htx: %d USDT perp symbols", len(out))
    return out


# ----- KuCoin Futures -----
def fetch_kucoin() -> list[dict]:
    """KuCoin Futures USDT-margined perpetual swaps.

    Single bulk call to /api/v1/contracts/active returns ~560 active contracts
    with fundingFeeRate (decimal), markPrice, turnoverOf24h (USD volume),
    and fundingRateGranularity (in milliseconds).

    Symbol format: 'XBTUSDTM' → strip 'USDTM' → 'XBT' → normalized to BTC.
    """
    r = requests.get("https://api-futures.kucoin.com/api/v1/contracts/active",
                     timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    data = r.json().get("data", []) or []
    now = int(time.time())
    out = []
    for c in data:
        if c.get("quoteCurrency") != "USDT":
            continue
        if c.get("status") != "Open":
            continue
        sym = c.get("symbol", "")
        if not sym.endswith("USDTM"):
            continue
        base = sym[:-5]  # strip "USDTM"
        if not base:
            continue
        # KuCoin uses XBT for Bitcoin
        if base == "XBT":
            base = "BTC"
        try:
            rate = float(c.get("fundingFeeRate", 0) or 0)
            mark = float(c.get("markPrice", 0) or 0)
            vol = float(c.get("turnoverOf24h", 0) or 0)
            granularity_ms = int(c.get("fundingRateGranularity", 28800000) or 28800000)
        except (TypeError, ValueError):
            continue
        if mark <= 0:
            continue
        interval_h = max(1, granularity_ms // 3600000)
        out.append({
            "exchange": "kucoin",
            "symbol": f"{base}USDT",
            "base": base,
            "funding_rate": rate,
            "funding_interval_hours": interval_h,
            "next_funding_time": 0,
            "mark_price": mark,
            "volume_24h_usd": vol,
            "fetched_at": now,
        })
    log.info("kucoin: %d USDT perp symbols", len(out))
    return out


# ----- BitMEX -----
def fetch_bitmex() -> list[dict]:
    """BitMEX USDT-quoted perpetual swaps.

    Single bulk call to /api/v1/instrument/active filtered by typ=FFWCSX
    returns all active perps with fundingRate, markPrice, foreignNotional24h
    (USD volume). Funding interval is 8h on BitMEX perps.
    """
    r = requests.get(
        "https://www.bitmex.com/api/v1/instrument/active",
        params={"count": 500},
        timeout=TIMEOUT, headers={"User-Agent": UA},
    )
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):
        return []
    now = int(time.time())
    out = []
    for inst in data:
        # Only perpetual swaps quoted in USDT
        if inst.get("typ") != "FFWCSX":
            continue
        if inst.get("quoteCurrency") != "USDT":
            continue
        sym = inst.get("symbol", "")
        if not sym.endswith("USDT"):
            continue
        base = sym[:-4]
        if not base:
            continue
        # BitMEX uses XBT for Bitcoin — normalize for cross-exchange consistency
        if base == "XBT":
            base = "BTC"
        try:
            rate = float(inst.get("fundingRate", 0) or 0)
            mark = float(inst.get("markPrice", 0) or 0)
            vol = float(inst.get("foreignNotional24h", 0) or 0)
        except (TypeError, ValueError):
            continue
        if mark <= 0:
            continue
        # Parse next funding time
        next_t = 0
        ft = inst.get("fundingTimestamp")
        if ft:
            try:
                from datetime import datetime
                next_t = int(datetime.fromisoformat(ft.replace("Z", "+00:00")).timestamp())
            except (ValueError, TypeError):
                next_t = 0
        out.append({
            "exchange": "bitmex",
            "symbol": f"{base}USDT",
            "base": base,
            "funding_rate": rate,
            "funding_interval_hours": 8,  # BitMEX perps are 8h
            "next_funding_time": next_t,
            "mark_price": mark,
            "volume_24h_usd": vol,
            "fetched_at": now,
        })
    log.info("bitmex: %d USDT perp symbols", len(out))
    return out


# ----- BingX -----
def fetch_bingx() -> list[dict]:
    """BingX USDT-margined perpetual futures.

    Two bulk calls:
      - /openApi/swap/v2/quote/premiumIndex → fundingRate + fundingIntervalHours + markPrice
      - /openApi/swap/v2/quote/ticker        → quoteVolume (USD)

    Symbol format: 'BTC-USDT' → strip '-USDT' → 'BTC'.
    """
    base_url = "https://open-api.bingx.com/openApi/swap/v2/quote"
    r = requests.get(f"{base_url}/premiumIndex", timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    premium = {item["symbol"]: item for item in r.json().get("data", []) or []}

    rr = requests.get(f"{base_url}/ticker", timeout=TIMEOUT, headers={"User-Agent": UA})
    rr.raise_for_status()
    tickers = {item["symbol"]: item for item in rr.json().get("data", []) or []}

    now = int(time.time())
    out = []
    for sym, p in premium.items():
        if not sym.endswith("-USDT"):
            continue
        base = sym[:-5]  # strip "-USDT"
        if not base:
            continue
        try:
            rate = float(p.get("lastFundingRate", 0) or 0)
            mark = float(p.get("markPrice", 0) or 0)
            interval = int(p.get("fundingIntervalHours", 8))
            next_t = int(p.get("nextFundingTime", 0) or 0) // 1000
        except (TypeError, ValueError):
            continue
        if mark <= 0:
            continue
        t = tickers.get(sym, {})
        try:
            vol = float(t.get("quoteVolume", 0) or 0)
        except (TypeError, ValueError):
            vol = 0.0
        out.append({
            "exchange": "bingx",
            "symbol": f"{base}USDT",
            "base": base,
            "funding_rate": rate,
            "funding_interval_hours": interval,
            "next_funding_time": next_t,
            "mark_price": mark,
            "volume_24h_usd": vol,
            "fetched_at": now,
        })
    log.info("bingx: %d USDT perp symbols", len(out))
    return out


# ----- Kraken Futures -----
def fetch_kraken() -> list[dict]:
    """Kraken Futures perpetuals.

    Single bulk call to /derivatives/api/v3/tickers returns ~320 perp markets
    with fundingRate, markPrice, volumeQuote (USD volume). Funding interval is
    1 hour on Kraken Futures.

    Symbol format: 'PF_AUCTIONUSD' → strip 'PF_' prefix and 'USD' suffix.
    """
    r = requests.get("https://futures.kraken.com/derivatives/api/v3/tickers",
                     timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    data = r.json()
    if data.get("result") != "success":
        raise RuntimeError(f"kraken futures error: {data}")
    tickers = data.get("tickers", []) or []
    now = int(time.time())
    out = []
    for t in tickers:
        sym = t.get("symbol", "")
        if not sym.startswith("PF_"):
            continue
        if not sym.endswith("USD"):
            continue
        if t.get("suspended"):
            continue
        base = sym[3:-3]  # strip "PF_" and "USD"
        if not base or len(base) > 12:
            continue
        # Kraken uses XBT for Bitcoin — normalize to BTC for cross-exchange consistency
        if base == "XBT":
            base = "BTC"
        try:
            raw_rate = float(t.get("fundingRate", 0) or 0)
            mark = float(t.get("markPrice", 0) or 0)
            vol = float(t.get("volumeQuote", 0) or 0)
        except (TypeError, ValueError):
            continue
        if mark <= 0:
            continue
        # Kraken Futures returns fundingRate as USD-per-contract per period.
        # To get a normalized decimal rate (comparable to other exchanges),
        # divide by mark price.
        rate = raw_rate / mark
        out.append({
            "exchange": "kraken",
            "symbol": f"{base}USDT",
            "base": base,
            "funding_rate": rate,
            "funding_interval_hours": 1,  # Kraken Futures perp = 1h
            "next_funding_time": 0,
            "mark_price": mark,
            "volume_24h_usd": vol,
            "fetched_at": now,
        })
    log.info("kraken: %d active perp markets", len(out))
    return out


# ----- Bitfinex -----
def fetch_bitfinex() -> list[dict]:
    """Bitfinex USDT-margined perpetual futures.

    - /v2/conf/pub:list:pair:futures → list of all USDT perp pair codes
    - /v2/tickers?symbols=...        → bulk last/vol per symbol (vol is in BASE coin units)
    - /v2/status/deriv?keys=...      → bulk funding rate + mark price per symbol

    Symbol format: tBTCF0:USTF0 → BTC. Bitfinex uses 8h funding intervals.
    Volume in /tickers is in base coin; convert to USD by multiplying by mark price.
    """
    base_url = "https://api-pub.bitfinex.com/v2"
    # 1. List of perp pairs
    r = requests.get(f"{base_url}/conf/pub:list:pair:futures",
                     timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    pairs_resp = r.json()
    if not pairs_resp or not isinstance(pairs_resp[0], list):
        log.warning("bitfinex: unexpected pair list response")
        return []
    pairs = pairs_resp[0]  # list of like "BTCF0:USTF0"
    keys = ",".join("t" + p for p in pairs)

    # 2. Tickers (volume + last)
    r2 = requests.get(f"{base_url}/tickers", params={"symbols": keys},
                      timeout=TIMEOUT, headers={"User-Agent": UA})
    r2.raise_for_status()
    tickers = {}
    for t in r2.json():
        # ticker for trading pairs: [SYMBOL, BID, BID_SIZE, ASK, ASK_SIZE, DAILY_CHANGE, DAILY_CHANGE_RELATIVE, LAST_PRICE, VOLUME, HIGH, LOW]
        if isinstance(t, list) and len(t) >= 9:
            tickers[t[0]] = {"last": float(t[7]), "volume_base": float(t[8])}

    # 3. Deriv status (funding + mark)
    r3 = requests.get(f"{base_url}/status/deriv", params={"keys": keys},
                      timeout=TIMEOUT, headers={"User-Agent": UA})
    r3.raise_for_status()
    derivs = {}
    for d in r3.json():
        # [SYMBOL, MTS, _, DERIV_PRICE, SPOT_PRICE, _, INSURANCE, _, NEXT_FUNDING_TS_MS, NEXT_FUNDING_ACCRUED, NEXT_FUNDING_STEP, _, CURRENT_FUNDING, _, _, MARK_PRICE, ...]
        if isinstance(d, list) and len(d) >= 16:
            try:
                next_funding_ts = int(d[8]) // 1000 if d[8] else 0
                current_funding = float(d[12]) if d[12] is not None else 0.0
                mark_price = float(d[15]) if d[15] is not None else 0.0
                derivs[d[0]] = {
                    "funding_rate": current_funding,
                    "mark_price": mark_price,
                    "next_funding_time": next_funding_ts,
                }
            except (TypeError, ValueError):
                continue

    now = int(time.time())
    out = []
    for symbol_with_t in tickers.keys():
        # symbol is like "tBTCF0:USTF0" — strip t prefix and F0:USTF0 suffix
        if not symbol_with_t.startswith("t"):
            continue
        if not symbol_with_t.endswith("F0:USTF0"):
            continue
        base = symbol_with_t[1:-8]  # strip "t" and "F0:USTF0"
        # Filter out non-crypto bases (Bitfinex has indices like AUSTRALIA200IX, BVIV, etc)
        if len(base) > 12 or any(c.isdigit() for c in base) and not base.isdigit():
            # Allow leading-1000 multipliers but skip crazy index names
            if not (base.startswith("1000") or base.startswith("100")):
                if any(c in base for c in ["IX", "VIV"]):
                    continue
        if not derivs.get(symbol_with_t):
            continue
        d_info = derivs[symbol_with_t]
        t_info = tickers[symbol_with_t]
        mark = d_info["mark_price"] or t_info["last"]
        if mark <= 0:
            continue
        vol_usd = t_info["volume_base"] * mark
        out.append({
            "exchange": "bitfinex",
            "symbol": f"{base}USDT",
            "base": base,
            "funding_rate": d_info["funding_rate"],
            "funding_interval_hours": 8,  # Bitfinex perps are 8h
            "next_funding_time": d_info["next_funding_time"],
            "mark_price": mark,
            "volume_24h_usd": vol_usd,
            "fetched_at": now,
        })
    log.info("bitfinex: %d USDT perp symbols", len(out))
    return out


# ----- Gate.io -----
def fetch_gateio() -> list[dict]:
    """Gate.io USDT-margined futures.

    Two bulk calls:
      - /futures/usdt/contracts → funding_interval (seconds), in_delisting flag
      - /futures/usdt/tickers   → funding_rate, mark_price, volume_24h_quote (USDT volume)
    """
    base_url = "https://api.gateio.ws/api/v4/futures/usdt"
    # Contracts (intervals + delisting filter)
    r = requests.get(f"{base_url}/contracts", timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    intervals = {}
    delisted = set()
    for c in r.json():
        name = c.get("name", "")
        try:
            intervals[name] = max(1, int(c.get("funding_interval", 28800)) // 3600)
        except (TypeError, ValueError):
            intervals[name] = 8
        if c.get("in_delisting"):
            delisted.add(name)

    # Tickers (live data)
    rr = requests.get(f"{base_url}/tickers", timeout=TIMEOUT, headers={"User-Agent": UA})
    rr.raise_for_status()
    now = int(time.time())
    out = []
    for t in rr.json():
        name = t.get("contract", "")
        if not name.endswith("_USDT") or name in delisted:
            continue
        try:
            rate = float(t.get("funding_rate", 0) or 0)
            mark = float(t.get("mark_price", 0) or 0)
            vol = float(t.get("volume_24h_quote", 0) or 0)
        except (TypeError, ValueError):
            continue
        if mark <= 0:
            continue
        norm = name.replace("_", "")        # BTC_USDT → BTCUSDT
        base = name[:-5]                    # strip "_USDT"
        out.append({
            "exchange": "gateio",
            "symbol": norm,
            "base": base,
            "funding_rate": rate,
            "funding_interval_hours": intervals.get(name, 8),
            "next_funding_time": 0,
            "mark_price": mark,
            "volume_24h_usd": vol,
            "fetched_at": now,
        })
    log.info("gateio: %d USDT perp symbols", len(out))
    return out


# ----- Hyperliquid -----
def fetch_hyperliquid() -> list[dict]:
    """Hyperliquid USD-margined perpetuals.

    Single POST call to /info with type=metaAndAssetCtxs returns:
      - meta.universe: list of perp assets with name + szDecimals
      - ctxs: parallel list with funding (HOURLY rate), markPx, dayNtlVlm (USD volume)

    Funding interval is 1 hour (not 8h). Symbols are not USDT-suffixed because
    Hyperliquid is intrinsically USD-margined; we normalize to <BASE>USDT for
    consistency with other exchanges.
    """
    r = requests.post("https://api.hyperliquid.xyz/info",
                      json={"type": "metaAndAssetCtxs"},
                      timeout=TIMEOUT, headers={"User-Agent": UA, "Content-Type": "application/json"})
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list) or len(data) < 2:
        raise RuntimeError("hyperliquid: unexpected response shape")
    meta, ctxs = data[0], data[1]
    universe = meta.get("universe", []) or []
    now = int(time.time())
    out = []
    for i, asset in enumerate(universe):
        if i >= len(ctxs):
            break
        name = asset.get("name", "")
        if not name:
            continue
        ctx = ctxs[i]
        try:
            rate = float(ctx.get("funding", 0))
            mark = float(ctx.get("markPx", 0) or 0)
            vol = float(ctx.get("dayNtlVlm", 0) or 0)
        except (TypeError, ValueError):
            continue
        if mark <= 0:
            continue
        out.append({
            "exchange": "hyperliquid",
            "symbol": f"{name}USDT",
            "base": name,
            "funding_rate": rate,
            "funding_interval_hours": 1,  # Hyperliquid funding is hourly
            "next_funding_time": 0,
            "mark_price": mark,
            "volume_24h_usd": vol,
            "fetched_at": now,
        })
    log.info("hyperliquid: %d perp symbols", len(out))
    return out


# ----- MEXC -----
def fetch_mexc() -> list[dict]:
    """MEXC USDT-perpetual futures.

    - /api/v1/contract/funding_rate → all symbols with fundingRate + collectCycle (hours)
    - /api/v1/contract/ticker       → all symbols with fairPrice + amount24 (USDT volume)
    """
    base_url = "https://contract.mexc.com/api/v1/contract"
    r = requests.get(f"{base_url}/funding_rate", timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    rates = {}
    for it in r.json().get("data", []) or []:
        sym = it.get("symbol", "")
        try:
            rates[sym] = {
                "rate": float(it.get("fundingRate", 0)),
                "interval": int(it.get("collectCycle", 8)),
                "next": int(it.get("nextSettleTime", 0)) // 1000,
            }
        except (TypeError, ValueError):
            continue

    rr = requests.get(f"{base_url}/ticker", timeout=TIMEOUT, headers={"User-Agent": UA})
    rr.raise_for_status()
    tickers = {}
    for it in rr.json().get("data", []) or []:
        sym = it.get("symbol", "")
        try:
            tickers[sym] = {
                "price": float(it.get("fairPrice", 0) or 0),
                "vol_usd": float(it.get("amount24", 0) or 0),
            }
        except (TypeError, ValueError):
            continue

    now = int(time.time())
    out = []
    for sym, info in rates.items():
        # MEXC symbols look like "BTC_USDT" — normalize to "BTCUSDT"
        if not sym.endswith("_USDT"):
            continue
        norm = sym.replace("_", "")  # BTC_USDT → BTCUSDT
        base = sym[:-5]  # strip "_USDT"
        t = tickers.get(sym, {})
        if t.get("price", 0) <= 0:
            continue
        out.append({
            "exchange": "mexc",
            "symbol": norm,
            "base": base,
            "funding_rate": info["rate"],
            "funding_interval_hours": info["interval"],
            "next_funding_time": info["next"],
            "mark_price": t.get("price", 0),
            "volume_24h_usd": t.get("vol_usd", 0),
            "fetched_at": now,
        })
    log.info("mexc: %d USDT perp symbols", len(out))
    return out


# ----- Bitget -----
def fetch_bitget() -> list[dict]:
    """Bitget USDT-margined perpetual futures.

    Two bulk calls:
    - /api/v2/mix/market/tickers?productType=usdt-futures   → fundingRate + usdtVolume + markPrice
    - /api/v2/mix/market/current-fund-rate?productType=usdt-futures → fundingRateInterval (hours) per symbol
    """
    base_url = "https://api.bitget.com/api/v2/mix/market"
    # Tickers
    r = requests.get(f"{base_url}/tickers", params={"productType": "usdt-futures"},
                     timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    tickers = {item.get("symbol"): item for item in r.json().get("data", []) or []}

    # Current fund rate (gives intervals per symbol)
    rr = requests.get(f"{base_url}/current-fund-rate", params={"productType": "usdt-futures"},
                      timeout=TIMEOUT, headers={"User-Agent": UA})
    rr.raise_for_status()
    intervals = {}
    for it in rr.json().get("data", []) or []:
        sym = it.get("symbol")
        try:
            intervals[sym] = int(it.get("fundingRateInterval", 8))
        except (TypeError, ValueError):
            intervals[sym] = 8

    now = int(time.time())
    out = []
    for sym, t in tickers.items():
        if not _is_usdt_perp(sym):
            continue
        try:
            rate = float(t.get("fundingRate", 0) or 0)
            mark = float(t.get("markPrice", 0) or 0)
            vol = float(t.get("usdtVolume", 0) or 0)
        except (TypeError, ValueError):
            continue
        if mark <= 0:
            continue
        out.append({
            "exchange": "bitget",
            "symbol": sym,
            "base": _base_from_usdt(sym),
            "funding_rate": rate,
            "funding_interval_hours": intervals.get(sym, 8),
            "next_funding_time": 0,  # Bitget tickers don't return nextFundingTime, /current-fund-rate has nextUpdate but we skip for v0
            "mark_price": mark,
            "volume_24h_usd": vol,
            "fetched_at": now,
        })
    log.info("bitget: %d USDT perp symbols", len(out))
    return out


# ----- OKX -----
def _okx_tickers() -> dict[str, dict]:
    """Returns {instId: {vol_usd, last_price}} for all SWAPs.

    NOTE: OKX's `volCcy24h` for SWAP is in BASE coin units, NOT in quote (USDT).
    To get USD-denominated volume, multiply by `last` price.
    """
    r = requests.get("https://www.okx.com/api/v5/market/tickers",
                     params={"instType": "SWAP"},
                     timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    out = {}
    for item in r.json().get("data", []) or []:
        inst = item.get("instId", "")
        try:
            base_vol = float(item.get("volCcy24h", 0) or 0)
            last = float(item.get("last", 0) or 0)
        except (TypeError, ValueError):
            continue
        # Convert to USD: base_vol * last_price
        vol_usd = base_vol * last
        out[inst] = {"vol_usd": vol_usd, "last": last}
    return out


def fetch_okx() -> list[dict]:
    """OKX exposes funding-rate per-instrument only. Strategy:
    1. List all USDT-margined SWAP instruments
    2. Get tickers (bulk) for volume + last price
    3. Call /funding-rate per inst, batched to respect rate limit (~10 req/s public)
    """
    # 1. Instruments
    r = requests.get("https://www.okx.com/api/v5/public/instruments",
                     params={"instType": "SWAP"},
                     timeout=TIMEOUT, headers={"User-Agent": UA})
    r.raise_for_status()
    insts = r.json().get("data", []) or []
    usdt_swaps = [i["instId"] for i in insts if i.get("settleCcy") == "USDT"]
    log.info("okx: %d USDT-margined SWAP instruments", len(usdt_swaps))

    # 2. Tickers (volume)
    try:
        tickers = _okx_tickers()
    except Exception as e:
        log.warning("okx tickers fetch failed: %s", e)
        tickers = {}

    # 3. Per-instrument funding rate, parallelized with 8 workers.
    # Public rate limit is ~20 req/2s = 10 req/s — 8 workers stays comfortably under.
    from concurrent.futures import ThreadPoolExecutor, as_completed
    session = requests.Session()
    session.headers.update({"User-Agent": UA})

    def _one(inst: str) -> dict | None:
        try:
            rr = session.get("https://www.okx.com/api/v5/public/funding-rate",
                             params={"instId": inst}, timeout=10)
            if rr.status_code != 200:
                return None
            jj = rr.json()
            rows = jj.get("data", []) or []
            if not rows:
                return None
            row = rows[0]
            rate = float(row.get("fundingRate", 0))
            next_t = int(row.get("nextFundingTime", 0)) // 1000
            prev_t = int(row.get("fundingTime", 0)) // 1000
            interval = 8
            if next_t and prev_t and next_t > prev_t:
                interval = max(1, round((next_t - prev_t) / 3600))
            if not inst.endswith("-USDT-SWAP"):
                return None
            base = inst.removesuffix("-USDT-SWAP")
            if "-" in base or not base:
                return None
            tinfo = tickers.get(inst, {})
            return {
                "exchange": "okx",
                "symbol": f"{base}USDT",
                "base": base,
                "funding_rate": rate,
                "funding_interval_hours": interval,
                "next_funding_time": next_t,
                "mark_price": tinfo.get("last", 0.0),
                "volume_24h_usd": tinfo.get("vol_usd", 0.0),
                "fetched_at": int(time.time()),
            }
        except Exception:
            return None

    out = []
    failures = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        futures = [ex.submit(_one, inst) for inst in usdt_swaps]
        for f in as_completed(futures):
            r = f.result()
            if r is None:
                failures += 1
            else:
                out.append(r)
    log.info("okx: %d USDT perp funding rates fetched (%d failures)", len(out), failures)
    return out


COLLECTORS = {
    "binance": fetch_binance,
    "bybit": fetch_bybit,
    "okx": fetch_okx,
    "bitget": fetch_bitget,
    "mexc": fetch_mexc,
    "hyperliquid": fetch_hyperliquid,
    "gateio": fetch_gateio,
    "dydx": fetch_dydx,
    "bitfinex": fetch_bitfinex,
    "kraken": fetch_kraken,
    "bingx": fetch_bingx,
    "bitmex": fetch_bitmex,
    "kucoin": fetch_kucoin,
    "htx": fetch_htx,
    "phemex": fetch_phemex,
    "btse": fetch_btse,
    "coinbase_intx": fetch_coinbase_intx,
    "deribit": fetch_deribit,
    "whitebit": fetch_whitebit,
    "backpack": fetch_backpack,
}
EXCHANGES = list(COLLECTORS.keys())


def collect_all(exchanges: Iterable[str]) -> int:
    total = 0
    for ex in exchanges:
        try:
            rows = COLLECTORS[ex]()
            n = insert_rates(rows)
            total += n
            log.info("%s: inserted %d rows", ex, n)
        except Exception as e:
            log.error("%s: collection failed: %s", ex, e, exc_info=False)
    return total


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--exchanges", default="binance,bybit", help="comma-separated, default binance,bybit")
    p.add_argument("--loop", type=int, default=0, help="if >0, run forever sleeping N seconds between fetches")
    args = p.parse_args()

    init_db()
    migrate_add_volume_column()
    exchanges = [e.strip() for e in args.exchanges.split(",") if e.strip()]
    log.info("collector starting, exchanges=%s loop=%ss", exchanges, args.loop)

    if args.loop <= 0:
        n = collect_all(exchanges)
        log.info("one-shot complete, %d rows total", n)
        log.info("stats: %s", stats())
        return

    while True:
        try:
            n = collect_all(exchanges)
            log.info("cycle complete, %d rows", n)
        except Exception as e:
            log.error("cycle failed: %s", e, exc_info=True)
        time.sleep(args.loop)


if __name__ == "__main__":
    main()
