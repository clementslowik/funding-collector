"""Daily Telegram summary — API client version (no local DB).

Unlike telegram_daily_summary.py (which uses the funding_collector library to
fetch and store data locally), this script consumes the public Funding Finder
HTTP API directly. It is the simplest possible "Telegram bot from a cron job"
recipe and only depends on `requests`.

Use this if you don't need to store history yourself and just want a daily
digest of cross-venue funding state pushed to a Telegram chat or channel.

Setup:
    pip install requests
    export TELEGRAM_BOT_TOKEN=123456:abcdef
    export TELEGRAM_CHAT_ID=12345
    # optional, defaults to the hosted free tier:
    export FUNDING_FINDER_BASE=https://fundingfinder.io

    python api_summary_telegram.py

Schedule via cron, e.g. daily at 08:00 UTC:
    0 8 * * * /usr/bin/python3 /path/to/api_summary_telegram.py
"""
import os
import sys
from datetime import datetime, timezone

import requests

BASE = os.environ.get("FUNDING_FINDER_BASE", "http://178.104.60.252:8083").rstrip("/")
TIMEOUT = 10


def get(path: str, **params) -> dict:
    r = requests.get(f"{BASE}{path}", params=params, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()


def fmt_pct(v: float) -> str:
    return f"{v:+,.2f}%" if abs(v) < 1000 else f"{v:+,.0f}%"


def main() -> int:
    # 1. Sentiment majors — single call, no math required
    sentiment = get("/api/funding/sentiment").get("sentiment", {})

    # 2. Top 5 cross-exchange arb (gross APY)
    arb = get("/api/funding/arb", min_volume=10_000_000, limit=5).get("opportunities", [])

    # 3. Top 5 divergence dislocations (perps where venues disagree)
    div = get("/api/funding/divergence", min_venues=3,
              min_volume=5_000_000, limit=5).get("rows", [])

    # 4. Format the message
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "*Funding Finder — daily summary*",
        f"_{now}_",
        "",
        "*Sentiment majors:*",
    ]
    for base, info in sentiment.items():
        if info is None:
            lines.append(f"  - {base}: no data")
            continue
        lines.append(
            f"  - {base}: {info['interpretation']} "
            f"({info['avg_annualized_pct']:+.2f}% APY, {info['venues']} venues)"
        )
    lines.append("")

    lines.append("*Top 5 arb (vol ≥ $10M):*")
    if not arb:
        lines.append("  _no opportunities matching filter_")
    for o in arb:
        lines.append(
            f"  - `{o['base']}`: long {o['long_exchange']} / short {o['short_exchange']} → "
            f"*{o['annualized_yield_pct']:.0f}% APY*"
        )
    lines.append("")

    lines.append("*Top 5 divergence (≥3 venues, vol ≥ $5M):*")
    if not div:
        lines.append("  _no divergence rows_")
    for d in div:
        lines.append(
            f"  - `{d['base']}` ({d['venue_count']} venues): "
            f"stddev {fmt_pct(d['stddev_annualized_pct'])} APY · "
            f"{d['low_venue']} {fmt_pct(d['low_annualized_pct'])} → "
            f"{d['high_venue']} {fmt_pct(d['high_annualized_pct'])}"
        )
    lines.append("")
    lines.append(f"Live dashboard: {BASE}/")

    message = "\n".join(lines)
    print(message)
    print()

    # 5. Send to Telegram (if creds present)
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat_id):
        print("(no TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID, skipping send)")
        return 0

    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data={"chat_id": chat_id, "text": message, "parse_mode": "Markdown"},
        timeout=TIMEOUT,
    )
    ok = r.json().get("ok")
    print(f"Telegram send: {'OK' if ok else 'FAILED — ' + r.text}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
