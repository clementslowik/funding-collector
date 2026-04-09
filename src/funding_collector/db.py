"""SQLite schema and helpers for Funding Finder."""
from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

DB_PATH = Path(os.environ.get("FUNDING_COLLECTOR_DB", "funding.db")).resolve()
DB_PATH.parent.mkdir(parents=True, exist_ok=True)


def set_db_path(path) -> None:
    """Override the DB path at runtime (call before any other DB function)."""
    global DB_PATH
    DB_PATH = Path(path).resolve()
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

SCHEMA = """
CREATE TABLE IF NOT EXISTS funding_rates (
    exchange TEXT NOT NULL,
    symbol TEXT NOT NULL,
    base TEXT NOT NULL,
    funding_rate REAL NOT NULL,
    funding_interval_hours INTEGER NOT NULL DEFAULT 8,
    next_funding_time INTEGER,
    mark_price REAL,
    volume_24h_usd REAL DEFAULT 0,
    fetched_at INTEGER NOT NULL,
    PRIMARY KEY (exchange, symbol, fetched_at)
);

CREATE INDEX IF NOT EXISTS idx_funding_latest
ON funding_rates(symbol, fetched_at DESC);

CREATE INDEX IF NOT EXISTS idx_funding_exchange_time
ON funding_rates(exchange, fetched_at DESC);

CREATE TABLE IF NOT EXISTS api_keys (
    key TEXT PRIMARY KEY,
    label TEXT,
    tier TEXT NOT NULL DEFAULT 'free',
    rate_limit_per_min INTEGER NOT NULL DEFAULT 60,
    history_hours_max INTEGER NOT NULL DEFAULT 24,
    created_at INTEGER NOT NULL,
    last_used_at INTEGER,
    revoked INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS api_usage (
    key TEXT NOT NULL,
    day TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key, day)
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    api_key TEXT NOT NULL,
    base TEXT,
    min_yield_pct REAL NOT NULL DEFAULT 100,
    min_volume_usd REAL NOT NULL DEFAULT 5000000,
    exchanges TEXT,
    telegram_chat_id TEXT,
    cooldown_seconds INTEGER NOT NULL DEFAULT 3600,
    created_at INTEGER NOT NULL,
    last_triggered_at INTEGER,
    enabled INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_alerts_enabled ON alerts(enabled, api_key);
"""

# Tier definitions — kept as a constant so api.py can reference it
TIERS = {
    "free":    {"rate_limit_per_min": 60,   "history_hours_max": 24},
    "trader":  {"rate_limit_per_min": 600,  "history_hours_max": 720},   # 30 days
    "pro":     {"rate_limit_per_min": 3000, "history_hours_max": 8760},  # 1 year
}


@contextmanager
def conn():
    c = sqlite3.connect(str(DB_PATH))
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init_db() -> None:
    with conn() as c:
        c.executescript(SCHEMA)


def insert_rates(rows: list[dict]) -> int:
    if not rows:
        return 0
    with conn() as c:
        cur = c.executemany(
            """INSERT OR REPLACE INTO funding_rates
               (exchange, symbol, base, funding_rate, funding_interval_hours,
                next_funding_time, mark_price, volume_24h_usd, fetched_at)
               VALUES (:exchange, :symbol, :base, :funding_rate,
                       :funding_interval_hours, :next_funding_time,
                       :mark_price, :volume_24h_usd, :fetched_at)""",
            rows,
        )
        return cur.rowcount


def migrate_add_volume_column() -> None:
    """Idempotent: add volume_24h_usd column if missing on existing DBs."""
    with conn() as c:
        cols = [r[1] for r in c.execute("PRAGMA table_info(funding_rates)").fetchall()]
        if "volume_24h_usd" not in cols:
            c.execute("ALTER TABLE funding_rates ADD COLUMN volume_24h_usd REAL DEFAULT 0")


def latest_per_symbol(min_age_seconds: int = 900) -> list[dict]:
    """Return the most recent row per (exchange, symbol) within freshness window."""
    cutoff = int(time.time()) - min_age_seconds
    with conn() as c:
        rows = c.execute(
            """SELECT fr.* FROM funding_rates fr
               INNER JOIN (
                 SELECT exchange, symbol, MAX(fetched_at) AS max_ts
                 FROM funding_rates
                 WHERE fetched_at >= ?
                 GROUP BY exchange, symbol
               ) latest
               ON fr.exchange = latest.exchange
                  AND fr.symbol = latest.symbol
                  AND fr.fetched_at = latest.max_ts
               ORDER BY fr.symbol, fr.exchange""",
            (cutoff,),
        ).fetchall()
    return [dict(r) for r in rows]


def history_for(symbol: str, exchange: str | None = None, hours: int = 168) -> list[dict]:
    cutoff = int(time.time()) - hours * 3600
    with conn() as c:
        if exchange:
            rows = c.execute(
                """SELECT * FROM funding_rates
                   WHERE symbol = ? AND exchange = ? AND fetched_at >= ?
                   ORDER BY fetched_at""",
                (symbol, exchange, cutoff),
            ).fetchall()
        else:
            rows = c.execute(
                """SELECT * FROM funding_rates
                   WHERE symbol = ? AND fetched_at >= ?
                   ORDER BY fetched_at""",
                (symbol, cutoff),
            ).fetchall()
    return [dict(r) for r in rows]


# ----- API key management -----

def create_api_key(label: str, tier: str = "free") -> str:
    """Create a new API key for the given tier. Returns the key string."""
    import secrets
    if tier not in TIERS:
        raise ValueError(f"unknown tier: {tier}")
    key = "ff_" + secrets.token_urlsafe(24)
    cfg = TIERS[tier]
    with conn() as c:
        c.execute(
            """INSERT INTO api_keys (key, label, tier, rate_limit_per_min, history_hours_max, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (key, label, tier, cfg["rate_limit_per_min"], cfg["history_hours_max"], int(time.time())),
        )
    return key


def get_api_key(key: str) -> dict | None:
    """Returns the api_key row as a dict, or None if missing/revoked."""
    with conn() as c:
        row = c.execute(
            "SELECT * FROM api_keys WHERE key = ? AND revoked = 0",
            (key,),
        ).fetchone()
    return dict(row) if row else None


def touch_api_key(key: str) -> None:
    with conn() as c:
        c.execute("UPDATE api_keys SET last_used_at = ? WHERE key = ?", (int(time.time()), key))


def increment_api_usage(key: str) -> int:
    """Atomically increment the usage counter for the key for today, return new count."""
    from datetime import datetime, timezone as _tz
    today = datetime.now(_tz.utc).strftime("%Y-%m-%d")
    with conn() as c:
        c.execute(
            """INSERT INTO api_usage (key, day, count) VALUES (?, ?, 1)
               ON CONFLICT(key, day) DO UPDATE SET count = count + 1""",
            (key, today),
        )
        n = c.execute("SELECT count FROM api_usage WHERE key = ? AND day = ?", (key, today)).fetchone()[0]
    return n


def list_api_keys() -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT key, label, tier, rate_limit_per_min, history_hours_max, created_at, last_used_at, revoked FROM api_keys ORDER BY created_at"
        ).fetchall()
    return [dict(r) for r in rows]


def revoke_api_key(key: str) -> bool:
    with conn() as c:
        c.execute("UPDATE api_keys SET revoked = 1 WHERE key = ?", (key,))
    return True


# ----- Alerts management -----

def create_alert(api_key: str, base: str | None, min_yield_pct: float,
                 min_volume_usd: float, exchanges: str | None,
                 telegram_chat_id: str | None, cooldown_seconds: int = 3600) -> int:
    """Create a new alert. Returns the alert id."""
    with conn() as c:
        cur = c.execute(
            """INSERT INTO alerts (api_key, base, min_yield_pct, min_volume_usd,
                                   exchanges, telegram_chat_id, cooldown_seconds, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (api_key, base, min_yield_pct, min_volume_usd, exchanges,
             telegram_chat_id, cooldown_seconds, int(time.time())),
        )
        return cur.lastrowid


def list_alerts_for_key(api_key: str) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM alerts WHERE api_key = ? ORDER BY created_at DESC",
            (api_key,),
        ).fetchall()
    return [dict(r) for r in rows]


def list_active_alerts() -> list[dict]:
    """All enabled alerts. Used by the alerts worker process."""
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM alerts WHERE enabled = 1",
        ).fetchall()
    return [dict(r) for r in rows]


def update_alert_triggered(alert_id: int) -> None:
    with conn() as c:
        c.execute(
            "UPDATE alerts SET last_triggered_at = ? WHERE id = ?",
            (int(time.time()), alert_id),
        )


def delete_alert(alert_id: int, api_key: str) -> bool:
    """Delete an alert. Requires api_key match for safety."""
    with conn() as c:
        cur = c.execute(
            "DELETE FROM alerts WHERE id = ? AND api_key = ?",
            (alert_id, api_key),
        )
        return cur.rowcount > 0


def stats() -> dict:
    with conn() as c:
        n = c.execute("SELECT COUNT(*) FROM funding_rates").fetchone()[0]
        last = c.execute("SELECT MAX(fetched_at) FROM funding_rates").fetchone()[0]
        per_ex = c.execute(
            """SELECT exchange, COUNT(DISTINCT symbol) AS symbols, MAX(fetched_at) AS last
               FROM funding_rates GROUP BY exchange"""
        ).fetchall()
    return {
        "total_rows": n,
        "last_fetched_at": last,
        "exchanges": [dict(r) for r in per_ex],
    }


if __name__ == "__main__":
    init_db()
    print("db initialized at", DB_PATH)
    print("stats:", stats())
