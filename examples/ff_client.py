"""ff_client.py — Tiny Python client library for the hosted Funding Finder API.

A 50-line wrapper around the hosted Funding Finder service that's friendlier
than raw `requests.get(...)` calls. Use this if you don't want to self-host
the OSS data collector but want a Pythonic way to consume the hosted scanner.

Usage:
    from ff_client import FundingFinder
    ff = FundingFinder(api_key="ff_xxx")  # api_key optional, defaults to free tier

    # Top arb opportunities
    opps = ff.arb(min_yield=10, min_volume=10_000_000, limit=10)
    for o in opps:
        print(o['base'], o['annualized_yield_pct'])

    # Sentiment summary
    s = ff.summary()
    print(s['sentiment_majors'])

    # History for BTC over the last 24h
    hist = ff.history('BTC', hours=24)
"""
import requests


class FundingFinder:
    def __init__(self, api_key: str | None = None,
                 base_url: str = "http://178.104.60.252:8083"):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        if api_key:
            self.session.headers["X-API-Key"] = api_key

    def _get(self, path: str, **params):
        r = self.session.get(self.base_url + path, params=params, timeout=15)
        r.raise_for_status()
        return r.json()

    def health(self) -> dict:
        return self._get("/api/health")

    def version(self) -> dict:
        return self._get("/api/version")

    def stats(self) -> dict:
        return self._get("/api/stats")

    def summary(self) -> dict:
        return self._get("/api/summary")

    def current(self) -> list[dict]:
        return self._get("/api/funding/current")["rows"]

    def arb(self, min_yield: float = 0, min_volume: float = 1_000_000,
            limit: int = 100, notional: float = 0,
            exchanges: list[str] | None = None) -> list[dict]:
        params: dict = {"min_yield": min_yield, "min_volume": min_volume, "limit": limit}
        if notional > 0:
            params["notional"] = notional
        if exchanges:
            params["exchanges"] = ",".join(exchanges)
        return self._get("/api/funding/arb", **params)["opportunities"]

    def extremes(self, n: int = 20) -> dict:
        return self._get("/api/funding/extremes", n=n)

    def symbol(self, base: str) -> dict:
        return self._get(f"/api/funding/symbol/{base}")

    def by_exchange(self, exchange: str, sort: str = "annualized") -> list[dict]:
        return self._get(f"/api/funding/by_exchange/{exchange}", sort=sort)["rows"]

    def best_pair(self, ex_a: str, ex_b: str) -> list[dict]:
        return self._get(f"/api/funding/best_pair/{ex_a}/{ex_b}")["opportunities"]

    def cross(self, base: str) -> dict:
        return self._get(f"/api/funding/cross/{base}")

    def history(self, base: str, hours: int = 24,
                exchange: str | None = None) -> list[dict]:
        params: dict = {"hours": hours}
        if exchange:
            params["exchange"] = exchange
        return self._get(f"/api/funding/history/{base}", **params)["series"]


if __name__ == "__main__":
    # Quick demo
    ff = FundingFinder()
    print("Health:", ff.health()["status"])
    print()
    print("Top 5 arb opportunities (vol >= $10M):")
    for o in ff.arb(min_yield=10, min_volume=10_000_000, limit=5):
        print(f"  {o['base']:10s} APY {o['annualized_yield_pct']:+9.1f}%  "
              f"long {o['long_exchange']}/short {o['short_exchange']}")
    print()
    s = ff.summary()
    print("Sentiment majors:")
    for k, v in s.get("sentiment_majors", {}).items():
        print(f"  {k}: {v['interpretation']} ({v['avg_annualized_pct']:+.2f}% APY)")
