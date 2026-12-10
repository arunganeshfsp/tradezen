"""
Provider registry — single source of truth for which MarketDataProvider
the application uses.

Usage:
    from providers.registry import get_provider

    snaps = get_provider().get_market_data(tokens)

To switch providers (e.g. during testing or vendor migration):
    from providers.registry import set_provider
    from providers.zerodha import ZerodhaProvider   # future
    set_provider(ZerodhaProvider())

The broker gate (/broker-gate, public/mgmt/broker-gate.html — see
agent-artifacts/context/data-layer.md's 2026-12-10 entry) lets this be
switched between "zebu" and "angelone" at runtime, no restart needed, via
set_primary_provider() below. The choice is persisted in SQLite
(app_settings) and overrides the MARKET_DATA_PROVIDER env var once set.

Nothing outside this file should instantiate a provider directly.
"""

from __future__ import annotations
import os
from .base import MarketDataProvider
from .fallback import FallbackProvider

_provider: FallbackProvider | None = None
_primary_name: str | None = None

_SETTING_KEY = "broker_gate_primary"

# "zebu" or "angelone" — which one is primary by default, before any
# broker-gate choice has been persisted. Defaults to zebu per 2026-12-07
# decision (see agent-artifacts/context/data-layer.md).
MARKET_DATA_PROVIDER = os.getenv("MARKET_DATA_PROVIDER", "zebu")


def _load_persisted_primary() -> str:
    try:
        from storage.sqlite_store import get_conn, app_setting_get
        conn = get_conn()
        val = app_setting_get(conn, _SETTING_KEY)
        conn.close()
        if val in ("zebu", "angelone"):
            return val
    except Exception:
        pass
    return MARKET_DATA_PROVIDER


def get_provider() -> MarketDataProvider:
    """Return the active provider — primary wrapped with a fallback to the
    other, per the broker gate's persisted choice (or MARKET_DATA_PROVIDER
    if none set yet). Initialised once, on first call."""
    global _provider, _primary_name
    if _provider is None:
        from .angel_one import AngelOneProvider
        from .zebu import ZebuProvider
        import logging

        angel = AngelOneProvider()
        zebu  = ZebuProvider()
        _primary_name = _load_persisted_primary()
        if _primary_name == "angelone":
            _provider = FallbackProvider(primary=angel, secondary=zebu)
        else:
            _primary_name = "zebu"
            _provider = FallbackProvider(primary=zebu, secondary=angel)
        logging.getLogger(__name__).info(
            f"[registry] provider initialised — primary={_primary_name}"
        )
    return _provider


def get_primary_name() -> str:
    """Which provider is currently tried first — 'zebu' or 'angelone'."""
    get_provider()
    return _primary_name


def set_primary_provider(name: str) -> None:
    """Switch the active broker at runtime — persisted (survives restarts),
    no process restart needed: flips the live FallbackProvider in place."""
    global _primary_name
    if name not in ("zebu", "angelone"):
        raise ValueError(f"unknown provider '{name}' — must be 'zebu' or 'angelone'")
    provider = get_provider()
    if name != _primary_name:
        provider.swap_primary()
        _primary_name = name

    from storage.sqlite_store import get_conn, app_setting_set
    conn = get_conn()
    app_setting_set(conn, _SETTING_KEY, name)
    conn.close()
    import logging
    logging.getLogger(__name__).info(f"[registry] primary provider switched to {name}")


def set_provider(p: MarketDataProvider) -> None:
    """
    Replace the active provider.
    Call this at startup (config-driven) or in tests (mock provider).
    """
    global _provider
    _provider = p
    import logging
    logging.getLogger(__name__).info(f"[registry] provider set to {type(p).__name__}")
