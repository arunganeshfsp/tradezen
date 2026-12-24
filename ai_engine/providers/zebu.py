"""
Zebu (MYNT OAuth / Noren) implementation of MarketDataProvider.

Known gaps vs Angel One — see agent-artifacts/context/data-layer.md:
  - GetQuotes has no true exchange-wide total buy/sell quantity (tbq/tsq —
    that's WebSocket-only). buy_pct/sell_pct here sum the 5 depth levels
    GetQuotes does return (bq1..bq5 / sq1..sq5) — closer than top-of-book
    alone, but still capped at L5, not the full book. pct_change/prev_close
    are computed in get_market_data() from GetQuotes' unlabeled "c" field
    (believed to be previous close — see that method's comment; this used
    to just stay at 0.0 always, which silently broke every ORB-SIM "move
    >= X%" filter whenever X>0 while Zebu was primary, fixed 2026-12-24).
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
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pandas as pd
import requests

from .base import MarketDataProvider, MarketSnapshot
from config.zebu_credentials import ZEBU_BASE_URL, get_access_token, get_uid

log = logging.getLogger(__name__)

_HTTP_TIMEOUT = 12
_MASTER_DIR   = os.path.join("data", "zebu_masters")
_ANGEL_MASTER = os.path.join("data", "instrument_master.json")
# GetQuotes has no batch/multi-token variant, so a whole-universe scan is one
# HTTP call per token — this bounds how many run concurrently. Zebu's actual
# rate limit isn't documented; 10 is a conservative guess, not a measured value.
_QUOTE_WORKERS = 10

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
        self._nifty_index_token: str | None = None
        self._nifty_future_tsym: str | None = None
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
                    if len(parts) < 5 or not parts[1].strip().isdigit():
                        continue  # header row or malformed line
                    # Columns: Exchange,Token,LotSize,Symbol,TradingSymbol,Instrument,TickSize
                    # TradingSymbol (index 4) is what matches Angel One's SYMBOL-EQ convention.
                    token, symbol = parts[1].strip(), parts[4].strip()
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

    # ── Search / option chain (for the AI Signal engine — see
    #    agent-artifacts/context/data-layer.md, 2026-12-10 entry) ──────────────

    def search_scrip(self, exchange: str, text: str) -> list[dict]:
        """POST /SearchScrip — partial-text contract search. Used to resolve
        tokens (e.g. the NIFTY index) that aren't NSE EQ and so aren't covered
        by the symbol-master download used elsewhere in this file."""
        headers = self._headers()
        if not headers:
            return []
        try:
            resp = requests.post(
                f"{ZEBU_BASE_URL}/NorenWClientAPI/SearchScrip",
                data=f'jData={{"uid": "{get_uid() or ""}", "exch": "{exchange}", "stext": "{urllib.parse.quote_plus(text)}"}}',
                headers=headers, timeout=_HTTP_TIMEOUT,
            )
            d = resp.json()
            if d.get("stat") != "Ok":
                return []
            return d.get("values", [])
        except Exception as e:
            log.warning(f"[Zebu] search_scrip {exchange}/{text}: {e}")
            return []

    def nifty_index_token(self) -> str | None:
        """Zebu's own token for the NIFTY 50 index (NSE). Cached per instance.

        Zebu's NSE symbol-master download (used by _zebu_master above) only
        confirmed to cover EQ rows — this uses SearchScrip instead, since the
        index isn't guaranteed to be in that file. The exact instname/tsym
        convention Zebu uses for the index row is unverified (no live test
        run yet) — this matches on common Noren-platform conventions and logs
        every candidate row so a human can confirm/adjust after a live check."""
        if self._nifty_index_token is not None:
            return self._nifty_index_token
        results = self.search_scrip("NSE", "NIFTY")
        if not results:
            log.warning("[Zebu] SearchScrip NSE/NIFTY returned nothing")
            return None
        # Exact tsym match only — matching on instname (UNDIND/INDEX) alone was too
        # loose and matched sibling indices first (e.g. "NIFTY NEXT 50", which is
        # also UNDIND), resolving the wrong token ahead of the real "NIFTY 50" row.
        for r in results:
            tsym = str(r.get("tsym", "")).upper()
            if tsym in ("NIFTY 50", "NIFTY-INDEX", "NIFTY INDEX", "NIFTY"):
                self._nifty_index_token = str(r.get("token"))
                log.info(f"[Zebu] NIFTY index token resolved: {self._nifty_index_token} (tsym={tsym})")
                return self._nifty_index_token
        log.warning(f"[Zebu] could not identify NIFTY index row among candidates: {results}")
        return None

    def nifty_near_future_tsym(self) -> str | None:
        """GetOptionChain's `tsym` field is the trading symbol of an actual NFO
        contract (option or future) — confirmed against the Noren-platform API
        docs (profitmax.profitmart.in/ApiDocs, same backend as Zebu/MYNT): "Trading
        symbol of any of the option or future. Option chain for that underlying
        will be returned." The bare index name "NIFTY" is not a contract and
        always 404/invalid-symbols — this is the bug behind the recurring
        "Zebu option chain came back empty" fallback (see
        agent-artifacts/context/data-layer.md, 2026-12-23).

        Resolves the nearest-expiry NIFTY (not NIFTYFPI/NIFTYNXT50 — SearchScrip
        "NIFTY" matches all three) FUTIDX contract and uses its tsym as the seed
        — GetOptionChain returns the whole chain for that underlying regardless
        of whether the seed contract itself is a future or an option."""
        if self._nifty_future_tsym is not None:
            return self._nifty_future_tsym
        results = self.search_scrip("NFO", "NIFTY")
        futs = [r for r in results if r.get("instname") == "FUTIDX" and r.get("symname") == "NIFTY"]
        if not futs:
            log.warning(f"[Zebu] no NIFTY FUTIDX row among NFO/NIFTY candidates: {results}")
            return None
        def _expiry(r):
            try:
                return datetime.strptime(r.get("exd", ""), "%d-%b-%Y")
            except ValueError:
                return datetime.max
        nearest = min(futs, key=_expiry)
        self._nifty_future_tsym = str(nearest.get("tsym"))
        log.info(f"[Zebu] NIFTY near-future tsym resolved: {self._nifty_future_tsym}")
        return self._nifty_future_tsym

    def get_option_chain(self, exchange: str, tradingsymbol: str, strike_price: float, count: int = 5) -> list[dict]:
        """POST /GetOptionChain — Zebu resolves the ATM±count strikes server
        side (unlike Angel One, where we build this from a locally downloaded
        instrument master). Response field names (exch/tsym/token/optt/strprc)
        are best-effort from third-party docs, not verified against a live
        call — log the raw response the first time this runs so it can be
        checked. `tradingsymbol` is the underlying's name (e.g. "NIFTY");
        whether Zebu expects the bare underlying or a specific futures
        contract symbol here is also unverified."""
        headers = self._headers()
        if not headers:
            return []
        try:
            resp = requests.post(
                f"{ZEBU_BASE_URL}/NorenWClientAPI/GetOptionChain",
                data=f'jData={{"uid": "{get_uid() or ""}", "exch": "{exchange}", '
                     f'"tsym": "{urllib.parse.quote_plus(tradingsymbol)}", '
                     f'"strprc": "{strike_price}", "cnt": "{count}"}}',
                headers=headers, timeout=_HTTP_TIMEOUT,
            )
            d = resp.json()
            if isinstance(d, dict) and d.get("stat") != "Ok":
                log.warning(f"[Zebu] GetOptionChain failed: {d}")
                # Diagnostic: the bare underlying name (e.g. "NIFTY") isn't a real NFO
                # trading symbol — dump SearchScrip's actual contract rows so the real
                # tsym convention can be read off live data instead of guessed again.
                candidates = self.search_scrip(exchange, tradingsymbol)
                log.warning(f"[Zebu] GetOptionChain diagnostic — SearchScrip {exchange}/{tradingsymbol} candidates: {candidates[:15]}")
                return []
            values = d.get("values", []) if isinstance(d, dict) else d
            log.debug(f"[Zebu] GetOptionChain raw response: {values}")
            return values or []
        except Exception as e:
            log.warning(f"[Zebu] get_option_chain {exchange}/{tradingsymbol}: {e}")
            return []

    def ltp_by_zebu_token(self, zebu_token: str, exchange: str) -> float | None:
        """GetQuotes by a token already in Zebu's own numbering (e.g. from
        nifty_index_token() or get_option_chain()) — unlike get_ltp()/
        get_market_data() above, which take an Angel One token and translate
        it via the NSE EQ symbol-master lookup."""
        headers = self._headers()
        if not headers:
            return None
        try:
            resp = requests.post(
                f"{ZEBU_BASE_URL}/NorenWClientAPI/GetQuotes",
                data=f'jData={{"uid": "{get_uid() or ""}", "exch": "{exchange}", "token": "{zebu_token}"}}',
                headers=headers, timeout=_HTTP_TIMEOUT,
            )
            d = resp.json()
            if d.get("stat") == "Ok" and d.get("lp") is not None:
                return round(float(d["lp"]), 2)
        except Exception as e:
            log.warning(f"[Zebu] ltp_by_zebu_token {exchange}/{zebu_token}: {e}")
        return None

    # ── MarketDataProvider implementation ────────────────────────────────────

    def get_ltp(self, tokens: list[str], exchange: str = "NSE") -> dict[str, float]:
        headers = self._headers()
        if not headers:
            return {}

        def _fetch(tok: str) -> tuple[str, float] | None:
            ztok = self._zebu_token(tok, exchange)
            if not ztok:
                return None
            try:
                resp = requests.post(
                    f"{ZEBU_BASE_URL}/NorenWClientAPI/GetQuotes",
                    data=f'jData={{"uid": "{get_uid() or ""}", "exch": "{exchange}", "token": "{ztok}"}}',
                    headers=headers, timeout=_HTTP_TIMEOUT,
                )
                data = resp.json()
                if data.get("stat") == "Ok" and data.get("lp") is not None:
                    return str(tok), round(float(data["lp"]), 2)
            except Exception as e:
                log.warning(f"[Zebu] get_ltp {tok}: {e}")
            return None

        out: dict[str, float] = {}
        with ThreadPoolExecutor(max_workers=_QUOTE_WORKERS) as pool:
            for result in pool.map(_fetch, tokens):
                if result:
                    out[result[0]] = result[1]
        return out

    def get_market_data(self, tokens: list[str], exchange: str = "NSE") -> list[MarketSnapshot]:
        headers = self._headers()
        if not headers:
            return []

        def _fetch(tok: str) -> MarketSnapshot | None:
            ztok = self._zebu_token(tok, exchange)
            if not ztok:
                return None
            try:
                resp = requests.post(
                    f"{ZEBU_BASE_URL}/NorenWClientAPI/GetQuotes",
                    data=f'jData={{"uid": "{get_uid() or ""}", "exch": "{exchange}", "token": "{ztok}"}}',
                    headers=headers, timeout=_HTTP_TIMEOUT,
                )
                d = resp.json()
                if d.get("stat") != "Ok" or d.get("lp") is None:
                    return None
                # 5-level depth sum — closer to Angel One's exchange-wide total
                # buy/sell quantity than top-of-book alone, though still not
                # identical (tbq/tsq cover the full book; GetQuotes caps at L5).
                bq = sum(int(float(d.get(f"bq{i}") or 0)) for i in range(1, 6))
                sq = sum(int(float(d.get(f"sq{i}") or 0)) for i in range(1, 6))
                total = bq + sq
                # GetQuotes has no labeled "previous close"/"% change" field (see the
                # header comment above) — pct_change defaulted to 0.0 forever, which
                # silently broke every "move >= X%" filter in ORB-SIM whenever X>0
                # (every Zebu-quoted stock always looked like 0% change). "c" is
                # unlabeled in the one response example seen, but sits where Noren's
                # previous-close value belongs — compute pct_change from it; if it's
                # ever not actually previous close, worst case is the same 0.0 this
                # already was, not a new failure mode.
                ltp        = round(float(d["lp"]), 2)
                prev_close = round(float(d.get("c") or 0), 2)
                pct_change = round((ltp - prev_close) / prev_close * 100, 2) if prev_close else 0.0
                return MarketSnapshot(
                    token      = str(tok),
                    ltp        = ltp,
                    open       = round(float(d.get("o") or 0), 2),
                    high       = round(float(d.get("h") or 0), 2),
                    low        = round(float(d.get("l") or 0), 2),
                    prev_close = prev_close,
                    pct_change = pct_change,
                    volume     = int(float(d.get("v") or 0)),
                    buy_qty    = bq,
                    sell_qty   = sq,
                    buy_pct    = round(bq / total * 100, 1) if total else 0.0,
                    sell_pct   = round(sq / total * 100, 1) if total else 0.0,
                    vwap       = round(float(d.get("ap") or 0), 2),
                )
            except Exception as e:
                log.warning(f"[Zebu] get_market_data {tok}: {e}")
            return None

        with ThreadPoolExecutor(max_workers=_QUOTE_WORKERS) as pool:
            return [s for s in pool.map(_fetch, tokens) if s is not None]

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
                data=f'jData={{"uid": "{get_uid() or ""}", "exch": "{exchange}", "token": "{ztok}", '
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
