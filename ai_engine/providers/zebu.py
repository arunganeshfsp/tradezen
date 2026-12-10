"""
Zebu (MYNT OAuth / Noren) implementation of MarketDataProvider.

Known gaps vs Angel One — see agent-artifacts/context/data-layer.md:
  - GetQuotes has no true exchange-wide total buy/sell quantity (tbq/tsq —
    that's WebSocket-only). buy_pct/sell_pct here sum the 5 depth levels
    GetQuotes does return (bq1..bq5 / sq1..sq5) — closer than top-of-book
    alone, but still capped at L5, not the full book. pct_change/prev_close
    aren't available from GetQuotes at all and stay at 0.
  - One token per GetQuotes call (no batching).
  - Zebu's per-exchange symbol-master file layout (column order/delimiter) is
    not officially documented — the parser below is a best guess from
    third-party sources and must be verified against the real downloaded file.
"""

from __future__ import annotations

import io
import os
import json
import time
import zipfile
import logging
import threading
from datetime import datetime, timedelta

import pandas as pd
import requests

from .base import MarketDataProvider, MarketSnapshot
from config.zebu_credentials import ZEBU_BASE_URL, get_access_token

log = logging.getLogger(__name__)

_HTTP_TIMEOUT = 12
_MASTER_DIR   = os.path.join("data", "zebu_masters")
_ANGEL_MASTER = os.path.join("data", "instrument_master.json")

_INTERVAL_MIN = {
    "ONE_MINUTE": "1", "THREE_MINUTE": "3", "FIVE_MINUTE": "5",
    "TEN_MINUTE": "10", "FIFTEEN_MINUTE": "15", "THIRTY_MINUTE": "30",
    "ONE_HOUR": "60",
}


def _ist_to_epoch(s: str) -> int:
    """'YYYY-MM-DD HH:MM' (IST wall-clock, naive) -> UTC epoch seconds."""
    dt_ist = datetime.strptime(s, "%Y-%m-%d %H:%M")
    dt_utc = dt_ist - timedelta(hours=5, minutes=30)
    return int((dt_utc - datetime(1970, 1, 1)).total_seconds())


class ZebuProvider(MarketDataProvider):
    """Each instance owns its own symbol-mapping caches; the OAuth token itself
    is shared/persisted at the module level in config.zebu_credentials."""

    def __init__(self):
        self._angel_sym_cache: dict = {}
        self._zebu_master_cache: dict = {}   # exchange -> {symbol: token}
        self._lock = threading.Lock()

    # ── Session ──────────────────────────────────────────────────────────────

    def _headers(self) -> dict | None:
        tok = get_access_token()
        if not tok:
            return None
        return {"Content-Type": "text/plain", "Authorization": f"Bearer {tok}"}

    # ── Symbol mapping ───────────────────────────────────────────────────────

    def _angel_symbol(self, token: str) -> str | None:
        """Angel One token -> 'SYMBOL-EQ', from the shared instrument master
        file (same convention as main.py's _live_tradingsymbol)."""
        if not self._angel_sym_cache:
            try:
                with open(_ANGEL_MASTER, "r") as f:
                    raw = json.load(f)
                self._angel_sym_cache = {
                    str(inst["token"]): inst["symbol"]
                    for inst in raw
                    if inst.get("exch_seg") == "NSE"
                    and inst.get("instrumenttype") == ""
                    and inst.get("symbol", "").endswith("-EQ")
                }
            except Exception as e:
                log.warning(f"[Zebu] Angel One instrument master unavailable: {e}")
                return None
        return self._angel_sym_cache.get(str(token))

    def _zebu_master(self, exchange: str) -> dict:
        """exchange -> {symbol: zebu_token}, downloaded once per day."""
        with self._lock:
            if exchange in self._zebu_master_cache:
                return self._zebu_master_cache[exchange]
            path = os.path.join(_MASTER_DIR, f"{exchange}_symbols.txt")
            if not (os.path.exists(path) and
                    datetime.fromtimestamp(os.path.getmtime(path)).date() == datetime.now().date()):
                self._download_master(exchange, path)
            mapping: dict = {}
            try:
                with open(path, "r", errors="ignore") as f:
                    lines = [ln.strip() for ln in f if ln.strip()]
                for ln in lines:
                    sep = "," if "," in ln else "|"
                    parts = ln.split(sep)
                    if len(parts) < 2 or not parts[1].strip().isdigit():
                        continue  # header row or malformed line
                    symbol, token = parts[0].strip(), parts[1].strip()
                    mapping[symbol] = token
            except Exception as e:
                log.warning(f"[Zebu] master file parse failed for {exchange}: {e}")
            self._zebu_master_cache[exchange] = mapping
            return mapping

    def _download_master(self, exchange: str, dest_path: str) -> None:
        headers = self._headers()
        if not headers:
            return
        try:
            resp = requests.get(
                f"{ZEBU_BASE_URL}/{exchange}_symbols.txt.zip",
                headers={"Authorization": headers["Authorization"]},
                timeout=30,
            )
            resp.raise_for_status()
            zf = zipfile.ZipFile(io.BytesIO(resp.content))
            name = next(n for n in zf.namelist() if n.endswith(".txt"))
            os.makedirs(_MASTER_DIR, exist_ok=True)
            with open(dest_path, "wb") as f:
                f.write(zf.read(name))
        except Exception as e:
            log.warning(f"[Zebu] master download failed for {exchange}: {e}")

    def _zebu_token(self, angel_token: str, exchange: str) -> str | None:
        symbol = self._angel_symbol(angel_token)
        if not symbol:
            return None
        return self._zebu_master(exchange).get(symbol)

    # ── MarketDataProvider implementation ────────────────────────────────────

    def get_ltp(self, tokens: list[str], exchange: str = "NSE") -> dict[str, float]:
        headers = self._headers()
        if not headers:
            return {}
        out: dict[str, float] = {}
        for tok in tokens:
            ztok = self._zebu_token(tok, exchange)
            if not ztok:
                continue
            try:
                resp = requests.post(
                    f"{ZEBU_BASE_URL}/NorenWClientAPI/GetQuotes",
                    data=f'jData={{"uid": "", "exch": "{exchange}", "token": "{ztok}"}}',
                    headers=headers, timeout=_HTTP_TIMEOUT,
                )
                data = resp.json()
                if data.get("stat") == "Ok" and data.get("lp") is not None:
                    out[str(tok)] = round(float(data["lp"]), 2)
            except Exception as e:
                log.warning(f"[Zebu] get_ltp {tok}: {e}")
        return out

    def get_market_data(self, tokens: list[str], exchange: str = "NSE") -> list[MarketSnapshot]:
        headers = self._headers()
        if not headers:
            return []
        out: list[MarketSnapshot] = []
        for tok in tokens:
            ztok = self._zebu_token(tok, exchange)
            if not ztok:
                continue
            try:
                resp = requests.post(
                    f"{ZEBU_BASE_URL}/NorenWClientAPI/GetQuotes",
                    data=f'jData={{"uid": "", "exch": "{exchange}", "token": "{ztok}"}}',
                    headers=headers, timeout=_HTTP_TIMEOUT,
                )
                d = resp.json()
                if d.get("stat") != "Ok" or d.get("lp") is None:
                    continue
                # 5-level depth sum — closer to Angel One's exchange-wide total
                # buy/sell quantity than top-of-book alone, though still not
                # identical (tbq/tsq cover the full book; GetQuotes caps at L5).
                bq = sum(int(float(d.get(f"bq{i}") or 0)) for i in range(1, 6))
                sq = sum(int(float(d.get(f"sq{i}") or 0)) for i in range(1, 6))
                total = bq + sq
                out.append(MarketSnapshot(
                    token    = str(tok),
                    ltp      = round(float(d["lp"]), 2),
                    open     = round(float(d.get("o") or 0), 2),
                    high     = round(float(d.get("h") or 0), 2),
                    low      = round(float(d.get("l") or 0), 2),
                    volume   = int(float(d.get("v") or 0)),
                    buy_qty  = bq,
                    sell_qty = sq,
                    buy_pct  = round(bq / total * 100, 1) if total else 0.0,
                    sell_pct = round(sq / total * 100, 1) if total else 0.0,
                ))
            except Exception as e:
                log.warning(f"[Zebu] get_market_data {tok}: {e}")
        return out

    def get_candles(
        self, token: str, exchange: str, interval: str, from_dt: str, to_dt: str,
    ) -> pd.DataFrame:
        headers = self._headers()
        ztok = self._zebu_token(token, exchange)
        if not headers or not ztok:
            return pd.DataFrame()
        try:
            if interval == "ONE_DAY":
                symbol = self._angel_symbol(token) or ""
                resp = requests.post(
                    f"{ZEBU_BASE_URL}/NorenWClientAPI/EODChartData",
                    data=f'jData={{"sym": "{exchange}:{symbol}", "from": {_ist_to_epoch(from_dt)}, "to": {_ist_to_epoch(to_dt)}}}',
                    headers=headers, timeout=_HTTP_TIMEOUT,
                )
                rows = resp.json()
                if not isinstance(rows, list):
                    return pd.DataFrame()
                return pd.DataFrame([{
                    "datetime": r.get("time"),
                    "open":     float(r.get("into") or 0),
                    "high":     float(r.get("inth") or 0),
                    "low":      float(r.get("intl") or 0),
                    "close":    float(r.get("intc") or 0),
                    "volume":   int(float(r.get("intv") or 0)),
                } for r in rows])

            intrv = _INTERVAL_MIN.get(interval, "1")
            resp = requests.post(
                f"{ZEBU_BASE_URL}/NorenWClientAPI/TPSeries",
                data=f'jData={{"uid": "", "exch": "{exchange}", "token": "{ztok}", '
                     f'"st": "{_ist_to_epoch(from_dt)}", "et": "{_ist_to_epoch(to_dt)}", "intrv": "{intrv}"}}',
                headers=headers, timeout=_HTTP_TIMEOUT,
            )
            rows = resp.json()
            if not isinstance(rows, list):
                return pd.DataFrame()
            return pd.DataFrame([{
                "datetime": r.get("time"),
                "open":     float(r.get("into") or 0),
                "high":     float(r.get("inth") or 0),
                "low":      float(r.get("intl") or 0),
                "close":    float(r.get("intc") or 0),
                "volume":   int(float(r.get("intv") or 0)),
            } for r in rows])
        except Exception as e:
            log.warning(f"[Zebu] get_candles {token}/{interval}: {e}")
            return pd.DataFrame()
