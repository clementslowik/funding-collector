# Contributing to funding-collector

Pull requests are welcome. The codebase is deliberately small (~700 lines) and the
design priorities are: **single source of truth for normalization**, **no magic**,
**no plugin systems**, **no broker abstractions**.

## What's in scope

- Additional exchanges (each as a `fetch_<name>` function in `collector.py` returning
  the same dict shape as the existing ones)
- Better rate-limit handling and retry backoff
- Tests (currently zero — would love a unittest suite)
- Better historical-data backfill story
- Async variant of the collector (using `httpx` or `aiohttp`)

## What's not in scope

- Broker / order execution layer — this library is data only
- "Smart routing" or "best execution" abstractions
- Heavy ORM (sqlite3 stdlib is enough)
- Plugin discovery systems
- Async-only refactor that breaks the simple synchronous API

## Adding a new exchange

The contract for an exchange `fetch_*` function:

```python
def fetch_<name>() -> list[dict]:
    """Returns one row per USDT-margined perpetual symbol."""
    ...
    return [
        {
            "exchange": "<name>",       # lowercase
            "symbol": "BTCUSDT",        # normalized: <BASE>USDT
            "base": "BTC",              # base coin only
            "funding_rate": 0.0001,     # per period, decimal (not %)
            "funding_interval_hours": 8,
            "next_funding_time": 1700000000,  # unix seconds
            "mark_price": 65000.0,
            "volume_24h_usd": 1234567.0,
            "fetched_at": int(time.time()),
        },
        ...
    ]
```

Then register it in the `COLLECTORS` dict at the bottom of `collector.py` and add
the corresponding entry in `__init__.py`. Update the README coverage table and
the CHANGELOG.

## Running locally

```bash
git clone <fork>
cd funding-collector
pip install -e .
funding-collector --exchanges binance,bybit,okx,bitget,mexc
```

This will create `./funding.db` with the latest snapshot.

## Code style

- Black-compatible. Run `black src/` if you have it.
- Type hints encouraged but not enforced.
- Commit messages: use conventional commit style (`feat:`, `fix:`, `docs:`, etc).

## Reporting bugs

Open an issue with:
- The exact `funding-collector --version` output
- The exchange that's failing
- A minimal reproduction (`funding-collector --exchanges <one>` output usually suffices)

If the failing exchange has changed its API, please link the relevant new endpoint
documentation in the issue.

## License

By contributing, you agree that your contributions will be licensed under the MIT
License (see [LICENSE](LICENSE)).
