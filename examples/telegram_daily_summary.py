"""Daily Telegram summary bot - example.

Demonstrates how to consume the funding_collector library to produce a daily
funding-rate summary and post it to a Telegram chat. Useful as a starter
template for your own bot.

Setup:
    pip install funding-collector requests
    export TELEGRAM_BOT_TOKEN=123456:abcdef
    export TELEGRAM_CHAT_ID=12345

    python telegram_daily_summary.py
"""
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone

import requests

from funding_collector import collect_all, init_db, latest_per_symbol, EXCHANGES
from funding_collector.db import set_db_path

set_db_path("./funding_telegram_summary.db")
init_db()

print("Collecting funding rates from all exchanges...")
collect_all(EXCHANGES)

rows = latest_per_symbol(min_age_seconds=900)
if not rows:
    print("no fresh data, abort")
    sys.exit(1)

def annualize(rate, hours=8):
    return rate * (24 / hours) * 365 * 100

# 1. Top 5 arbitrage opportunities (vol >= $10M on both legs)
by_base = defaultdict(list)
for r in rows:
    by_base[r["base"]].append(r)

top_arb = []
for base, group in by_base.items():
    liquid = [g for g in group if g["volume_24h_usd"] >= 10_000_000]
    if len(liquid) < 2:
        continue
    sg = sorted(liquid, key=lambda x: x["funding_rate"])
    low, high = sg[0], sg[-1]
    if low["exchange"] == high["exchange"]:
        continue
    spread = high["funding_rate"] - low["funding_rate"]
    if spread <= 0:
        continue
    ann = annualize(spread, low["funding_interval_hours"])
    top_arb.append((base, low["exchange"], high["exchange"], ann))
top_arb.sort(key=lambda x: -x[3])
top_arb = top_arb[:5]

# 2. Sentiment for BTC/ETH/SOL
sentiment = {}
for major in ("BTC", "ETH", "SOL"):
    major_rows = [r for r in rows if r["base"] == major]
    if major_rows:
        avg = sum(r["funding_rate"] for r in major_rows) / len(major_rows)
        interp = "overheated" if avg > 0.0003 else "fearful" if avg < -0.0001 else "neutral"
        sentiment[major] = (annualize(avg), interp)

# 3. Format the message
lines = ["*Funding Finder daily summary*", ""]
lines.append(f"_{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}_")
lines.append("")
lines.append("*Sentiment majors:*")
for k, (apy, interp) in sentiment.items():
    lines.append(f"  - {k}: {interp} ({apy:+.2f}% APY)")
lines.append("")
lines.append("*Top 5 cross-exchange arb (vol >= $10M):*")
for base, long_ex, short_ex, ann in top_arb:
    lines.append(f"  - `{base}`: long {long_ex} / short {short_ex} -> *{ann:.0f}% APY*")
lines.append("")
lines.append("Live: http://178.104.60.252:8083/")

message = "\n".join(lines)
print(message)
print()

# 4. Send to Telegram
token = os.environ.get("TELEGRAM_BOT_TOKEN")
chat_id = os.environ.get("TELEGRAM_CHAT_ID")
if not (token and chat_id):
    print("(no Telegram creds, skipping send)")
    sys.exit(0)

r = requests.post(
    f"https://api.telegram.org/bot{token}/sendMessage",
    data={"chat_id": chat_id, "text": message, "parse_mode": "Markdown"},
    timeout=10,
)
ok = r.json().get("ok")
print(f"Telegram send: {'OK' if ok else 'FAILED'}")
