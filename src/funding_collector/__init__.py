"""funding_collector — Open-source crypto perpetual funding rate collector.

A small, focused library to fetch funding rates from major USDT-margined perp
exchanges (Binance, Bybit, OKX) and store them in a normalized SQLite schema.

Use this as a building block for funding-rate arbitrage scanners, dashboards,
backtesting datasets, or alert bots. MIT licensed.
"""

from .collector import (
    fetch_binance,
    fetch_bybit,
    fetch_okx,
    fetch_bitget,
    fetch_mexc,
    fetch_hyperliquid,
    fetch_gateio,
    fetch_dydx,
    fetch_bitfinex,
    fetch_kraken,
    fetch_bingx,
    fetch_bitmex,
    fetch_kucoin,
    fetch_htx,
    fetch_phemex,
    fetch_btse,
    fetch_coinbase_intx,
    fetch_deribit,
    fetch_whitebit,
    fetch_backpack,
    collect_all,
    EXCHANGES,
)
from .db import (
    init_db,
    insert_rates,
    latest_per_symbol,
    history_for,
    stats,
    DB_PATH,
)

__version__ = "0.4.3"
__all__ = [
    "__version__",
    "fetch_binance",
    "fetch_bybit",
    "fetch_okx",
    "collect_all",
    "EXCHANGES",
    "init_db",
    "insert_rates",
    "latest_per_symbol",
    "history_for",
    "stats",
    "DB_PATH",
]
