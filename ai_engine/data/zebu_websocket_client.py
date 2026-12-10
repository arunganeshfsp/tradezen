"""
Zebu (Noren/MYNT) live tick WebSocket client — the Zebu analogue of
websocket_client.py (Angel One), used when the AI Signal engine starts on
the Zebu primary. See agent-artifacts/context/data-layer.md (2026-12-10).

The auth handshake and message types (ak/tk/tf/dk/df) below are copied
from the real myntapi package source (myntapi/noren_oauth.py's
NorenApi_oauth, verified by downloading and reading it directly) — we
don't depend on that package, same as our REST calls in providers/zebu.py,
we just replicate its wire protocol here with a plain WebSocketApp.

NOT verified against a live feed: the tick field names (lp, v, oi, bq1..5,
sq1..5, ft). They match the convention our own REST GetQuotes parsing
already relies on and the general Noren-platform convention, but no live
message has confirmed them — check [Zebu-WS] logs on first live run.
"""

from __future__ import annotations

import json
import logging
import threading
import time

import websocket

from core.market_state import MarketState
from config.zebu_credentials import ZEBU_BASE_URL, get_access_token, get_uid

log = logging.getLogger(__name__)


def _ws_url() -> str:
    host = ZEBU_BASE_URL.replace("https://", "").replace("http://", "")
    return f"wss://{host}/NorenWSAPI/"


def start_zebu_websocket(ce_token: str, pe_token: str, nifty_token: str, market_state: MarketState):
    """Starts the Zebu live feed and streams ticks into market_state — the
    same shared object the Angel One path uses, so SignalEngine itself
    doesn't need to know which broker is feeding it."""
    uid          = get_uid()
    access_token = get_access_token()
    if not uid or not access_token:
        log.warning("[Zebu-WS] missing uid or access token — cannot start feed")
        return

    # tf (delta) messages only carry changed fields — merge onto the last full
    # snapshot per token before translating, rather than feeding MarketState a
    # partial tick (Angel One's own feed always sends full depth per tick, so
    # MarketState.update()'s fallback logic wasn't built for split tk/tf).
    _last_raw: dict[str, dict] = {}
    _lock = threading.Lock()

    def _emit(token: str, fields: dict):
        with _lock:
            merged = _last_raw.setdefault(token, {})
            merged.update(fields)
            snapshot = dict(merged)

        out = {"token": token}
        if "lp" in snapshot:
            try:
                out["last_traded_price"] = float(snapshot["lp"]) * 100   # MarketState divides by 100
            except (TypeError, ValueError):
                pass
        if "oi" in snapshot:
            try:
                out["open_interest"] = float(snapshot["oi"])
            except (TypeError, ValueError):
                pass
        if "v" in snapshot:
            try:
                out["volume_trade_for_the_day"] = float(snapshot["v"])
            except (TypeError, ValueError):
                pass
        buy  = [{"quantity": float(snapshot[f"bq{i}"])} for i in range(1, 6) if snapshot.get(f"bq{i}") not in (None, "")]
        sell = [{"quantity": float(snapshot[f"sq{i}"])} for i in range(1, 6) if snapshot.get(f"sq{i}") not in (None, "")]
        if buy:
            out["best_5_buy_data"] = buy
        if sell:
            out["best_5_sell_data"] = sell
        if "ft" in snapshot:
            out["exchange_timestamp"] = snapshot["ft"]

        market_state.update(out)

    def on_open(ws):
        log.info("[Zebu-WS] socket opened — authenticating")
        ws.send(json.dumps({"t": "a", "uid": uid, "actid": uid, "accesstoken": access_token, "source": "API"}))

    def on_message(ws, message):
        try:
            res = json.loads(message)
        except Exception:
            return
        t = res.get("t")
        if t == "ak":
            if res.get("s") == "OK":
                log.info("[Zebu-WS] authenticated — subscribing to CE/PE + NIFTY spot")
                ws.send(json.dumps({"t": "d", "k": f"NFO|{ce_token}#NFO|{pe_token}"}))
                ws.send(json.dumps({"t": "t", "k": f"NSE|{nifty_token}"}))
            else:
                log.warning(f"[Zebu-WS] auth rejected: {res}")
            return
        if t in ("tk", "tf", "dk", "df"):
            token = str(res.get("tk", ""))
            if token:
                _emit(token, res)
            return
        log.debug(f"[Zebu-WS] unhandled message: {res}")

    def on_error(ws, error):
        log.warning(f"[Zebu-WS] error: {error}")

    def on_close(ws, *args):
        log.warning("[Zebu-WS] closed — reconnecting in 3s")
        time.sleep(3)
        start_zebu_websocket(ce_token, pe_token, nifty_token, market_state)

    ws = websocket.WebSocketApp(
        _ws_url(),
        on_open=on_open,
        on_message=on_message,
        on_error=on_error,
        on_close=on_close,
    )
    threading.Thread(
        target=ws.run_forever,
        kwargs={"ping_interval": 3, "ping_payload": '{"t":"h"}'},
        daemon=True,
    ).start()
