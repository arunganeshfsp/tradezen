"""
SQLite persistence layer for TradeZen AI engine.
Provides candle cache and market profile cache.
"""

import sqlite3
import os
import json
import logging
from datetime import datetime

log = logging.getLogger(__name__)

DB_PATH = os.path.join(os.path.dirname(__file__), "tradezen.db")


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    _ensure_tables(conn)
    return conn


def _ensure_tables(conn: sqlite3.Connection):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS candle_cache (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol_token TEXT NOT NULL,
            exchange     TEXT NOT NULL,
            interval     TEXT NOT NULL,
            datetime     TEXT NOT NULL,
            open         REAL,
            high         REAL,
            low          REAL,
            close        REAL,
            volume       INTEGER,
            fetched_at   TEXT,
            UNIQUE(symbol_token, exchange, interval, datetime)
        );

        CREATE TABLE IF NOT EXISTS daily_reports (
            date         TEXT PRIMARY KEY,
            data         TEXT NOT NULL,
            generated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS market_profile_cache (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol_token TEXT NOT NULL,
            exchange     TEXT NOT NULL,
            date         TEXT NOT NULL,
            tick_size    REAL NOT NULL,
            profile_json TEXT NOT NULL,
            computed_at  TEXT NOT NULL,
            UNIQUE(symbol_token, exchange, date, tick_size)
        );

        CREATE TABLE IF NOT EXISTS orb_candidates (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            date           TEXT NOT NULL,
            user_id        TEXT NOT NULL DEFAULT '',
            symbol         TEXT NOT NULL,
            token          TEXT NOT NULL,
            side           TEXT NOT NULL,
            ltp_0916       REAL,
            buy_pct        REAL,
            sell_pct       REAL,
            strength       REAL,
            bench_high     REAL,
            bench_low      REAL,
            sl_basis       TEXT DEFAULT 'VWAP',
            custom_sl_price REAL,
            status         TEXT DEFAULT 'WAITING',
            remark         TEXT,
            updated_at     TEXT,
            UNIQUE(date, user_id, symbol, side)
        );

        CREATE TABLE IF NOT EXISTS orb_stock_trades (
            id              TEXT PRIMARY KEY,
            date            TEXT NOT NULL,
            user_id         TEXT NOT NULL DEFAULT '',
            symbol          TEXT NOT NULL,
            direction       TEXT NOT NULL,
            day_high_at_entry REAL,
            day_low_at_entry  REAL,
            vwap_at_entry   REAL,
            trigger_price   REAL,
            entry_time      TEXT,
            sl_basis        TEXT,
            custom_sl_price REAL,
            stop_loss_price REAL,
            quantity        INTEGER,
            investment      REAL,
            sl_points       REAL,
            target_points   REAL,
            target_price    REAL,
            risk_reward     REAL,
            exit_price      REAL,
            exit_time       TEXT,
            outcome         TEXT DEFAULT 'OPEN',
            pnl             REAL DEFAULT 0,
            return_amount   REAL,
            close_price     REAL,
            remarks         TEXT,
            created_at      TEXT,
            updated_at      TEXT
        );

        CREATE TABLE IF NOT EXISTS orb_settings (
            user_id    TEXT NOT NULL DEFAULT '',
            key        TEXT NOT NULL,
            value      TEXT NOT NULL,
            updated_at TEXT,
            PRIMARY KEY (user_id, key)
        );

        CREATE TABLE IF NOT EXISTS stock_universe (
            symbol   TEXT NOT NULL,
            source   TEXT NOT NULL,
            added_at TEXT DEFAULT (datetime('now', 'localtime')),
            PRIMARY KEY (symbol, source)
        );

        CREATE TABLE IF NOT EXISTS orb_pnl_hwm (
            user_id    TEXT NOT NULL DEFAULT '',
            date       TEXT NOT NULL,
            pnl_high   REAL NOT NULL DEFAULT 0,
            pnl_low    REAL NOT NULL DEFAULT 0,
            updated_at TEXT,
            PRIMARY KEY (user_id, date)
        );

        CREATE TABLE IF NOT EXISTS zebu_oauth_token (
            id            INTEGER PRIMARY KEY CHECK (id = 1),
            access_token  TEXT NOT NULL,
            refresh_token TEXT NOT NULL,
            expires_at    TEXT NOT NULL,
            updated_at    TEXT NOT NULL,
            uid           TEXT
        );

        CREATE TABLE IF NOT EXISTS app_settings (
            key        TEXT PRIMARY KEY,
            value      TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
    """)
    conn.commit()
    _migrate_orb_user_scope(conn)
    _migrate_zebu_uid(conn)


def _migrate_zebu_uid(conn: sqlite3.Connection):
    """zebu_oauth_token predates the uid column (needed for the WebSocket auth
    handshake) — add it for tables created before 2026-12-10."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(zebu_oauth_token)")}
    if "uid" not in cols:
        conn.execute("ALTER TABLE zebu_oauth_token ADD COLUMN uid TEXT")
        conn.commit()


def _migrate_orb_user_scope(conn: sqlite3.Connection):
    """One-time rebuild of pre-multi-user ORB tables; existing rows become the shared ('') session."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(orb_stock_trades)")}
    if "user_id" not in cols:
        conn.execute("ALTER TABLE orb_stock_trades ADD COLUMN user_id TEXT NOT NULL DEFAULT ''")

    cols = {r[1] for r in conn.execute("PRAGMA table_info(orb_candidates)")}
    if "user_id" not in cols:
        conn.executescript("""
            ALTER TABLE orb_candidates RENAME TO _orb_candidates_v1;
            CREATE TABLE orb_candidates (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                date           TEXT NOT NULL,
                user_id        TEXT NOT NULL DEFAULT '',
                symbol         TEXT NOT NULL,
                token          TEXT NOT NULL,
                side           TEXT NOT NULL,
                ltp_0916       REAL,
                buy_pct        REAL,
                sell_pct       REAL,
                strength       REAL,
                bench_high     REAL,
                bench_low      REAL,
                sl_basis       TEXT DEFAULT 'VWAP',
                custom_sl_price REAL,
                status         TEXT DEFAULT 'WAITING',
                remark         TEXT,
                updated_at     TEXT,
                UNIQUE(date, user_id, symbol, side)
            );
            INSERT INTO orb_candidates
                (id, date, user_id, symbol, token, side, ltp_0916, buy_pct, sell_pct,
                 strength, bench_high, bench_low, sl_basis, custom_sl_price, status, remark, updated_at)
            SELECT id, date, '', symbol, token, side, ltp_0916, buy_pct, sell_pct,
                   strength, bench_high, bench_low, sl_basis, custom_sl_price, status, remark, updated_at
            FROM _orb_candidates_v1;
            DROP TABLE _orb_candidates_v1;
        """)

    cols = {r[1] for r in conn.execute("PRAGMA table_info(orb_settings)")}
    if "user_id" not in cols:
        conn.executescript("""
            ALTER TABLE orb_settings RENAME TO _orb_settings_v1;
            CREATE TABLE orb_settings (
                user_id    TEXT NOT NULL DEFAULT '',
                key        TEXT NOT NULL,
                value      TEXT NOT NULL,
                updated_at TEXT,
                PRIMARY KEY (user_id, key)
            );
            INSERT INTO orb_settings SELECT '', key, value, updated_at FROM _orb_settings_v1;
            DROP TABLE _orb_settings_v1;
        """)
    conn.commit()


# ── Candle cache helpers ───────────────────────────────────────────────────────

def get_cached_candles(conn, symbol_token, exchange, interval, from_dt, to_dt):
    """Return candles from cache for the given range, sorted ascending."""
    cur = conn.execute(
        """SELECT datetime, open, high, low, close, volume
           FROM candle_cache
           WHERE symbol_token=? AND exchange=? AND interval=?
             AND datetime >= ? AND datetime <= ?
           ORDER BY datetime ASC""",
        (symbol_token, exchange, interval, from_dt, to_dt),
    )
    return cur.fetchall()


def insert_candles(conn, symbol_token, exchange, interval, rows):
    """
    Insert candles into cache.
    rows: list of (datetime_str, open, high, low, close, volume)
    """
    now = datetime.utcnow().isoformat()
    conn.executemany(
        """INSERT OR REPLACE INTO candle_cache
           (symbol_token, exchange, interval, datetime, open, high, low, close, volume, fetched_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [(symbol_token, exchange, interval, r[0], r[1], r[2], r[3], r[4], r[5], now) for r in rows],
    )
    conn.commit()


# ── Profile cache helpers ──────────────────────────────────────────────────────

def get_cached_profile(conn, symbol_token, exchange, date, tick_size):
    cur = conn.execute(
        """SELECT profile_json FROM market_profile_cache
           WHERE symbol_token=? AND exchange=? AND date=? AND tick_size=?""",
        (symbol_token, exchange, date, tick_size),
    )
    row = cur.fetchone()
    return json.loads(row["profile_json"]) if row else None


def list_reports(conn):
    cur = conn.execute("SELECT date, generated_at, data FROM daily_reports ORDER BY date DESC")
    return [{"date": r["date"], "generated_at": r["generated_at"], **json.loads(r["data"])} for r in cur.fetchall()]


def get_report(conn, date):
    cur = conn.execute("SELECT data, generated_at FROM daily_reports WHERE date=?", (date,))
    row = cur.fetchone()
    if not row: return None
    return {"date": date, "generated_at": row["generated_at"], **json.loads(row["data"])}


def upsert_report(conn, date, data: dict):
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M")
    conn.execute(
        "INSERT OR REPLACE INTO daily_reports (date, data, generated_at) VALUES (?, ?, ?)",
        (date, json.dumps(data), now),
    )
    conn.commit()
    return now


def delete_report(conn, date) -> bool:
    cur = conn.execute("DELETE FROM daily_reports WHERE date=?", (date,))
    conn.commit()
    return cur.rowcount > 0


def upsert_profile(conn, symbol_token, exchange, date, tick_size, profile):
    now = datetime.utcnow().isoformat()
    conn.execute(
        """INSERT OR REPLACE INTO market_profile_cache
           (symbol_token, exchange, date, tick_size, profile_json, computed_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (symbol_token, exchange, date, tick_size, json.dumps(profile), now),
    )
    conn.commit()


# ── ORB Simulator helpers ──────────────────────────────────────────────────────

def orb_upsert_candidate(conn, date: str, symbol: str, token: str, side: str, data: dict,
                         user_id: str = ""):
    now = datetime.utcnow().isoformat()
    conn.execute(
        """INSERT INTO orb_candidates
               (date, user_id, symbol, token, side, ltp_0916, buy_pct, sell_pct, strength,
                bench_high, bench_low, sl_basis, custom_sl_price, status, remark, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(date, user_id, symbol, side) DO UPDATE SET
               token=excluded.token, ltp_0916=excluded.ltp_0916,
               buy_pct=excluded.buy_pct, sell_pct=excluded.sell_pct,
               strength=excluded.strength, bench_high=excluded.bench_high,
               bench_low=excluded.bench_low, status=excluded.status,
               remark=excluded.remark, updated_at=excluded.updated_at""",
        (date, user_id, symbol, token, side,
         data.get("ltp_0916"), data.get("buy_pct"), data.get("sell_pct"), data.get("strength"),
         data.get("bench_high"), data.get("bench_low"),
         data.get("sl_basis", "VWAP"), data.get("custom_sl_price"),
         data.get("status", "WAITING"), data.get("remark"), now),
    )
    conn.commit()


def orb_get_candidates(conn, date: str, user_id: str = None) -> list[dict]:
    """user_id=None returns all sessions; '' returns the shared session only."""
    if user_id is None:
        cur = conn.execute(
            "SELECT * FROM orb_candidates WHERE date=? ORDER BY side, strength DESC",
            (date,),
        )
    else:
        cur = conn.execute(
            "SELECT * FROM orb_candidates WHERE date=? AND user_id=? ORDER BY side, strength DESC",
            (date, user_id),
        )
    return [dict(r) for r in cur.fetchall()]


def orb_update_candidate_sl(
    conn, date: str, symbol: str, side: str, sl_basis: str, custom_sl_price=None,
    user_id: str = ""
) -> bool:
    """Returns False if candidate is already TRIGGERED (locked)."""
    cur = conn.execute(
        "SELECT status FROM orb_candidates WHERE date=? AND user_id=? AND symbol=? AND side=?",
        (date, user_id, symbol, side),
    )
    row = cur.fetchone()
    if not row or row["status"] == "TRIGGERED":
        return False
    conn.execute(
        """UPDATE orb_candidates
           SET sl_basis=?, custom_sl_price=?, updated_at=?
           WHERE date=? AND user_id=? AND symbol=? AND side=?""",
        (sl_basis, custom_sl_price, datetime.utcnow().isoformat(), date, user_id, symbol, side),
    )
    conn.commit()
    return True


def orb_update_candidate_status(
    conn, date: str, symbol: str, side: str, status: str, remark: str = None,
    user_id: str = ""
):
    conn.execute(
        """UPDATE orb_candidates
           SET status=?, remark=?, updated_at=?
           WHERE date=? AND user_id=? AND symbol=? AND side=?""",
        (status, remark, datetime.utcnow().isoformat(), date, user_id, symbol, side),
    )
    conn.commit()


def orb_insert_trade(conn, trade: dict):
    now = datetime.utcnow().isoformat()
    conn.execute(
        """INSERT OR IGNORE INTO orb_stock_trades
               (id, date, user_id, symbol, direction, day_high_at_entry, day_low_at_entry,
                vwap_at_entry, trigger_price, entry_time, sl_basis, custom_sl_price,
                stop_loss_price, quantity, investment, sl_points, target_points,
                target_price, risk_reward, exit_price, exit_time, outcome, pnl,
                return_amount, close_price, remarks, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (trade["id"], trade["date"], trade.get("user_id", ""), trade["symbol"], trade["direction"],
         trade.get("day_high_at_entry"), trade.get("day_low_at_entry"),
         trade.get("vwap_at_entry"), trade.get("trigger_price"), trade.get("entry_time"),
         trade.get("sl_basis"), trade.get("custom_sl_price"), trade.get("stop_loss_price"),
         trade.get("quantity"), trade.get("investment"), trade.get("sl_points"),
         trade.get("target_points"), trade.get("target_price"), trade.get("risk_reward"),
         trade.get("exit_price"), trade.get("exit_time"),
         trade.get("outcome", "OPEN"), trade.get("pnl", 0), trade.get("return_amount"),
         trade.get("close_price"), trade.get("remarks"), now, now),
    )
    conn.commit()


def orb_get_trades(conn, date: str, user_id: str = None) -> list[dict]:
    """user_id=None returns all sessions; '' returns the shared session only."""
    if user_id is None:
        cur = conn.execute(
            "SELECT * FROM orb_stock_trades WHERE date=? ORDER BY entry_time", (date,))
    else:
        cur = conn.execute(
            "SELECT * FROM orb_stock_trades WHERE date=? AND user_id=? ORDER BY entry_time",
            (date, user_id))
    return [dict(r) for r in cur.fetchall()]


def orb_get_open_trades(conn, date: str, user_id: str = None) -> list[dict]:
    if user_id is None:
        cur = conn.execute(
            "SELECT * FROM orb_stock_trades WHERE date=? AND outcome='OPEN'", (date,))
    else:
        cur = conn.execute(
            "SELECT * FROM orb_stock_trades WHERE date=? AND user_id=? AND outcome='OPEN'",
            (date, user_id))
    return [dict(r) for r in cur.fetchall()]


def orb_update_trade(conn, trade_id: str, updates: dict):
    updates["updated_at"] = datetime.utcnow().isoformat()
    cols  = ", ".join(f"{k}=?" for k in updates)
    vals  = list(updates.values()) + [trade_id]
    conn.execute(f"UPDATE orb_stock_trades SET {cols} WHERE id=?", vals)
    conn.commit()


# ── ORB P/L high-water / low-water mark (intraday equity-curve extremes) ────────

def orb_pnl_hwm_get(conn, date: str, user_id: str) -> tuple:
    """Return (pnl_high, pnl_low) for the day; (0.0, 0.0) if not tracked yet."""
    row = conn.execute("SELECT pnl_high, pnl_low FROM orb_pnl_hwm WHERE user_id=? AND date=?",
                       (user_id, date)).fetchone()
    return (row["pnl_high"], row["pnl_low"]) if row else (0.0, 0.0)


def orb_pnl_hwm_update(conn, date: str, user_id: str, current_pnl: float) -> tuple:
    """Fold current total P/L into the day's high/low water marks (both seeded at 0).
    day_high = max ever seen (≥0), day_low = min ever seen (≤0). Returns (high, low)."""
    row = conn.execute("SELECT pnl_high, pnl_low FROM orb_pnl_hwm WHERE user_id=? AND date=?",
                       (user_id, date)).fetchone()
    if row is None:
        high, low = max(0.0, current_pnl), min(0.0, current_pnl)
    else:
        high, low = max(row["pnl_high"], current_pnl), min(row["pnl_low"], current_pnl)
    high, low = round(high, 2), round(low, 2)
    conn.execute(
        """INSERT INTO orb_pnl_hwm (user_id, date, pnl_high, pnl_low, updated_at)
           VALUES (?,?,?,?,datetime('now'))
           ON CONFLICT(user_id, date) DO UPDATE SET
             pnl_high=excluded.pnl_high, pnl_low=excluded.pnl_low, updated_at=excluded.updated_at""",
        (user_id, date, high, low))
    conn.commit()
    return high, low


# ── ORB Settings helpers ───────────────────────────────────────────────────────

ORB_SETTING_DEFAULTS: dict = {
    "target_rupees":     "900",
    "universe":          "all_fno",
    "price_min":         "700",
    "price_max":         "7000",
    "dom_min_pct":       "50",
    "max_slots":         "5",
    "default_sl_basis":  "DAY_SMART",
    "candidate_cap":     "10",
    "entry_window_start": "09:20",
    "entry_window_end":   "10:30",
    "square_off_time":    "15:30",
    "sl_amount_rupees":  "900",
    "buy_min_chg_pct":    "1.0",
    "sell_min_chg_pct":   "1.0",
    "daily_loss_limit":     "0",
    "trailing_sl_points":   "0",
    "slippage_ticks":       "1",
    "brokerage_per_order":  "20",
    "min_vol_lakh":         "0",
    "require_live_dom":     "1",
    "entry_mode":           "breakout",
}


def orb_get_settings(conn, user_id: str = "") -> dict:
    cur = conn.execute("SELECT key, value FROM orb_settings WHERE user_id=?", (user_id,))
    stored = {r["key"]: r["value"] for r in cur.fetchall()}
    result = dict(ORB_SETTING_DEFAULTS)
    result.update(stored)
    result["target_rupees"]    = float(result["target_rupees"])
    result["price_min"]        = float(result["price_min"])
    result["price_max"]        = float(result["price_max"])
    result["dom_min_pct"]      = float(result["dom_min_pct"])
    result["max_slots"]        = int(result["max_slots"])
    result["candidate_cap"]    = int(result["candidate_cap"])
    result["sl_amount_rupees"] = float(result["sl_amount_rupees"])
    result["buy_min_chg_pct"]     = float(result.get("buy_min_chg_pct",  1.0))
    result["sell_min_chg_pct"]    = float(result.get("sell_min_chg_pct", 1.0))
    result.pop("auto_trigger_count", None)  # legacy: instant entries removed, all candidates wait for trigger
    result["daily_loss_limit"]    = float(result.get("daily_loss_limit", 0))
    result["trailing_sl_points"]  = float(result.get("trailing_sl_points", 0))
    result["slippage_ticks"]      = int(result.get("slippage_ticks", 1))
    result["brokerage_per_order"] = float(result.get("brokerage_per_order", 20))
    result["min_vol_lakh"]        = float(result.get("min_vol_lakh", 0))
    result["require_live_dom"]    = int(result.get("require_live_dom", 1))
    return result


def orb_upsert_settings(conn, updates: dict, user_id: str = ""):
    now = datetime.utcnow().isoformat()
    conn.executemany(
        "INSERT OR REPLACE INTO orb_settings (user_id, key, value, updated_at) VALUES (?,?,?,?)",
        [(user_id, k, str(v), now) for k, v in updates.items()],
    )
    conn.commit()


def orb_has_own_settings(conn, user_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM orb_settings WHERE user_id=? LIMIT 1", (user_id,)).fetchone() is not None


def orb_delete_settings(conn, user_id: str):
    conn.execute("DELETE FROM orb_settings WHERE user_id=?", (user_id,))
    conn.commit()


def orb_list_setting_users(conn) -> list[str]:
    cur = conn.execute("SELECT DISTINCT user_id FROM orb_settings WHERE user_id != ''")
    return [r["user_id"] for r in cur.fetchall()]


# ── Stock Universe helpers ─────────────────────────────────────────────────────

def stock_universe_import(conn, symbols: list, source: str) -> int:
    conn.execute("DELETE FROM stock_universe WHERE source=?", (source,))
    conn.executemany(
        "INSERT OR IGNORE INTO stock_universe (symbol, source) VALUES (?, ?)",
        [(s, source) for s in symbols],
    )
    conn.commit()
    return conn.execute("SELECT COUNT(*) FROM stock_universe WHERE source=?", (source,)).fetchone()[0]


def stock_universe_get(conn, source: str | None = None) -> list:
    if source:
        cur = conn.execute("SELECT symbol FROM stock_universe WHERE source=? ORDER BY symbol", (source,))
    else:
        cur = conn.execute("SELECT symbol FROM stock_universe ORDER BY symbol")
    return [r[0] for r in cur.fetchall()]


def stock_universe_counts(conn) -> dict:
    n500 = conn.execute("SELECT COUNT(*) FROM stock_universe WHERE source='nifty500'").fetchone()[0]
    fno  = conn.execute("SELECT COUNT(*) FROM stock_universe WHERE source='fno'").fetchone()[0]
    both = conn.execute(
        "SELECT COUNT(*) FROM stock_universe WHERE source='nifty500' AND symbol IN "
        "(SELECT symbol FROM stock_universe WHERE source='fno')"
    ).fetchone()[0]
    return {"nifty500": n500, "fno": fno, "both": both}


def stock_universe_clear(conn, source: str) -> int:
    cur = conn.execute("DELETE FROM stock_universe WHERE source=?", (source,))
    conn.commit()
    return cur.rowcount


# ── Zebu OAuth token (single row — one shared broker session for the app) ─────

def zebu_token_get(conn) -> dict | None:
    row = conn.execute("SELECT access_token, refresh_token, expires_at, uid FROM zebu_oauth_token WHERE id=1").fetchone()
    return dict(row) if row else None


def zebu_token_set(conn, access_token: str, refresh_token: str, expires_at: str, uid: str | None = None) -> None:
    """uid defaults to the previous row's value when not given (token refresh
    doesn't re-send it)."""
    conn.execute(
        """INSERT INTO zebu_oauth_token (id, access_token, refresh_token, expires_at, uid, updated_at)
           VALUES (1, ?, ?, ?, ?, datetime('now', 'localtime'))
           ON CONFLICT(id) DO UPDATE SET
               access_token=excluded.access_token,
               refresh_token=excluded.refresh_token,
               expires_at=excluded.expires_at,
               uid=COALESCE(excluded.uid, zebu_oauth_token.uid),
               updated_at=excluded.updated_at""",
        (access_token, refresh_token, expires_at, uid),
    )
    conn.commit()


# ── Generic app settings (single key/value rows, e.g. broker gate choice) ─────

def app_setting_get(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def app_setting_set(conn, key: str, value: str) -> None:
    conn.execute(
        """INSERT INTO app_settings (key, value, updated_at)
           VALUES (?, ?, datetime('now', 'localtime'))
           ON CONFLICT(key) DO UPDATE SET
               value=excluded.value,
               updated_at=excluded.updated_at""",
        (key, value),
    )
    conn.commit()
