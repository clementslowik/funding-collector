"""Quickstart example: collect funding rates from all 8 exchanges and print
the top 10 cross-exchange arbitrage opportunities.

Usage:
    pip install -e ..
    python quickstart.py

Expected runtime: ~12 seconds (most of it is OKX's per-instrument fetch).
Expected output: 8 exchanges fetched, ~3800 rows inserted, top 10 opportunities printed.
"""
from collections import defaultdict

from funding_collector import collect_all, init_db, latest_per_symbol, EXCHANGES
from funding_collector.db import set_db_path

set_db_path("./quickstart.db")
init_db()

print(f"Collecting funding rates from {len(EXCHANGES)} exchanges: {', '.join(EXCHANGES)}...")
collect_all(EXCHANGES)

rows = latest_per_symbol(min_age_seconds=900)
print(f"Got {len(rows)} fresh funding-rate rows.\n")

# Group by base coin
by_base = defaultdict(list)
for r in rows:
    by_base[r["base"]].append(r)

# Compute opportunities — liquid only
opportunities = []
for base, group in by_base.items():
    liquid = [g for g in group if g["volume_24h_usd"] >= 5_000_000]
    if len(liquid) < 2:
        continue
    sorted_g = sorted(liquid, key=lambda x: x["funding_rate"])
    long_leg = sorted_g[0]
    short_leg = sorted_g[-1]
    if long_leg["exchange"] == short_leg["exchange"]:
        continue
    spread = short_leg["funding_rate"] - long_leg["funding_rate"]
    if spread <= 0:
        continue
    interval_h = long_leg["funding_interval_hours"]
    apy = spread * (24 / interval_h) * 365 * 100
    opportunities.append({
        "base": base,
        "long_exchange": long_leg["exchange"],
        "short_exchange": short_leg["exchange"],
        "spread_pct": spread * 100,
        "annualized_yield_pct": apy,
        "min_volume_usd": min(long_leg["volume_24h_usd"], short_leg["volume_24h_usd"]),
    })

opportunities.sort(key=lambda x: -x["annualized_yield_pct"])

print("Top 10 cross-exchange funding arbitrage opportunities (volume >= $5M on both legs):\n")
print(f"{'BASE':<10} {'LONG':<10} {'SHORT':<10} {'SPREAD':>10} {'APY':>10} {'MIN VOL':>14}")
print("-" * 70)
for o in opportunities[:10]:
    print(f"{o['base']:<10} {o['long_exchange']:<10} {o['short_exchange']:<10} "
          f"{o['spread_pct']:>+9.4f}% {o['annualized_yield_pct']:>+9.1f}% "
          f"${o['min_volume_usd']/1e6:>11.1f}M")
