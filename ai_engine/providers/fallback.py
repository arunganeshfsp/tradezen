"""
Wraps two MarketDataProvider instances — tries primary first, falls back to
secondary for whatever the primary didn't return. Which provider is primary
is config-driven (see registry.py / MARKET_DATA_PROVIDER env var), not fixed.
"""

from __future__ import annotations

import logging
import pandas as pd

from .base import MarketDataProvider, MarketSnapshot

log = logging.getLogger(__name__)


class FallbackProvider(MarketDataProvider):

    def __init__(self, primary: MarketDataProvider, secondary: MarketDataProvider):
        self._primary = primary
        self._secondary = secondary

    def swap_primary(self) -> None:
        """Flip which provider is tried first — used by the broker-gate switch
        to change the active provider at runtime, with no restart needed."""
        self._primary, self._secondary = self._secondary, self._primary

    def _safe(self, fn, label, *a, **kw):
        try:
            return fn(*a, **kw)
        except Exception as e:
            log.warning(f"[Fallback] {label} failed: {e}")
            return None

    def get_ltp(self, tokens: list[str], exchange: str = "NSE") -> dict[str, float]:
        out = self._safe(self._primary.get_ltp, "primary.get_ltp", tokens, exchange) or {}
        missing = [t for t in tokens if str(t) not in out]
        if missing:
            out.update(self._safe(self._secondary.get_ltp, "secondary.get_ltp", missing, exchange) or {})
        return out

    def get_market_data(self, tokens: list[str], exchange: str = "NSE") -> list[MarketSnapshot]:
        out = self._safe(self._primary.get_market_data, "primary.get_market_data", tokens, exchange) or []
        got = {s.token for s in out}
        missing = [t for t in tokens if str(t) not in got]
        if missing:
            out = out + (self._safe(self._secondary.get_market_data, "secondary.get_market_data", missing, exchange) or [])
        return out

    def get_candles(self, token: str, exchange: str, interval: str, from_dt: str, to_dt: str) -> pd.DataFrame:
        df = self._safe(self._primary.get_candles, "primary.get_candles", token, exchange, interval, from_dt, to_dt)
        if df is None or df.empty:
            df = self._safe(self._secondary.get_candles, "secondary.get_candles", token, exchange, interval, from_dt, to_dt)
        return df if df is not None else pd.DataFrame()

    def get_session(self):
        """Passthrough for endpoints needing the raw broker session object —
        only meaningful when the active concrete provider exposes one."""
        for p in (self._primary, self._secondary):
            s = getattr(p, "get_session", lambda: None)()
            if s:
                return s
        return None
