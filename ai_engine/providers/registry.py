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

Nothing outside this file should instantiate a provider directly.
"""

from __future__ import annotations
import os
from .base import MarketDataProvider

_provider: MarketDataProvider | None = None

# "zebu" or "angelone" — which one is primary. The other is used as its
# automatic fallback. Defaults to zebu per 2026-12-07 decision (see
# agent-artifacts/context/data-layer.md) — change via .env, not here.
MARKET_DATA_PROVIDER = os.getenv("MARKET_DATA_PROVIDER", "zebu")


def get_provider() -> MarketDataProvider:
    """Return the active provider — primary wrapped with a fallback to the
    other, per MARKET_DATA_PROVIDER. Initialised once, on first call."""
    global _provider
    if _provider is None:
        from .angel_one import AngelOneProvider
        from .zebu import ZebuProvider
        from .fallback import FallbackProvider
        import logging

        angel = AngelOneProvider()
        zebu  = ZebuProvider()
        if MARKET_DATA_PROVIDER == "angelone":
            _provider = FallbackProvider(primary=angel, secondary=zebu)
        else:
            _provider = FallbackProvider(primary=zebu, secondary=angel)
        logging.getLogger(__name__).info(
            f"[registry] provider initialised — primary={MARKET_DATA_PROVIDER}"
        )
    return _provider


def set_provider(p: MarketDataProvider) -> None:
    """
    Replace the active provider.
    Call this at startup (config-driven) or in tests (mock provider).
    """
    global _provider
    _provider = p
    import logging
    logging.getLogger(__name__).info(f"[registry] provider set to {type(p).__name__}")
