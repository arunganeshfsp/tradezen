import os
import hashlib
import time
import logging
import threading
import requests
from dotenv import load_dotenv

env_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), '.env')
load_dotenv(env_path)

ZEBU_CLIENT_ID    = os.getenv("ZEBU_CLIENT_ID")
ZEBU_SECRET_KEY   = os.getenv("ZEBU_SECRET_KEY")
ZEBU_REDIRECT_URL = os.getenv("ZEBU_REDIRECT_URL")
ZEBU_ENV          = os.getenv("ZEBU_ENV", "production")  # "production" or "sandbox"

ZEBU_BASE_URL = "https://uat.mynt.in" if ZEBU_ENV == "sandbox" else "https://go.mynt.in"


def zebu_configured() -> bool:
    return bool(ZEBU_CLIENT_ID and ZEBU_SECRET_KEY and ZEBU_REDIRECT_URL)


def build_authorize_url() -> str:
    """URL to send the user's browser to for the one-time (or periodic) login step."""
    return f"{ZEBU_BASE_URL}/OAuthlogin/authorize/oauth?client_id={ZEBU_CLIENT_ID}"


def exchange_code_for_token(code: str) -> dict:
    """Exchange an OAuth authorization code for access_token + refresh_token.
    Raises on failure (stat != 'Ok')."""
    checksum = hashlib.sha256(f"{ZEBU_CLIENT_ID}{ZEBU_SECRET_KEY}{code}".encode()).hexdigest()
    resp = requests.post(
        f"{ZEBU_BASE_URL}/NorenWClientAPI/GenAcsTok",
        data=f'jData={{"code": "{code}", "checksum": "{checksum}"}}',
        headers={"Content-Type": "text/plain"},
        timeout=15,
    )
    data = resp.json()
    if data.get("stat") != "Ok":
        raise Exception(f"Zebu token exchange failed: {data.get('emsg', data)}")
    return data


def refresh_access_token(refresh_token: str) -> dict:
    """Raises on failure (stat != 'Ok'). Zebu does not return a new refresh_token here.
    No checksum per the one documentation found (an unofficial third-party mirror of
    Zebu's OAuth API docs, zebumyntapi.web.app) — its "Token Refresh" section shows only
    {"refresh_token": ...}, no checksum field (unlike GenAcsTok, which does need one).
    A live call added a checksum anyway as a guess when this first failed with a JSON
    decode error; that still 404'd ("Could not find a matching route") — a routing-level
    failure that wouldn't change based on payload content, so the checksum was never the
    real problem and has been removed again to match the only documentation available.
    The 404 itself is still unexplained: either this account/API tier doesn't have this
    route provisioned, or the third-party docs are stale/wrong about the path. Needs
    confirmation from Zebu/MYNT support rather than further guessing. The diagnostic
    (raw status + body on a non-JSON response) stays either way."""
    resp = requests.post(
        f"{ZEBU_BASE_URL}/NorenWClientAPI/RefreshToken",
        data=f'jData={{"refresh_token": "{refresh_token}"}}',
        headers={"Content-Type": "text/plain"},
        timeout=15,
    )
    try:
        data = resp.json()
    except ValueError:
        raise Exception(f"RefreshToken returned non-JSON (status {resp.status_code}): {resp.text[:300]!r}")
    if data.get("stat") != "Ok":
        raise Exception(f"Zebu token refresh failed: {data.get('emsg', data)}")
    return data


def persist_token(access_token: str, refresh_token: str, expires_in: str | int, uid: str | None = None) -> None:
    from storage.sqlite_store import get_conn, zebu_token_set
    expires_in = int(expires_in)
    # Zebu's "expires_in" field is actually an absolute epoch timestamp (confirmed from a
    # live response: it decoded to a date ~2 months out, not a short-lived duration). Treat
    # any value already in epoch-timestamp range as absolute instead of adding it to "now".
    expires_at = str(expires_in if expires_in > 10_000_000 else int(time.time()) + expires_in)
    conn = get_conn()
    zebu_token_set(conn, access_token, refresh_token, expires_at, uid)
    conn.close()


def load_persisted_token() -> dict | None:
    from storage.sqlite_store import get_conn, zebu_token_get
    conn = get_conn()
    tok = zebu_token_get(conn)
    conn.close()
    return tok


_token_lock  = threading.Lock()
_cached_tok  = {"access_token": None, "expires_at": 0.0}

# In-memory "does the user need to relogin right now" flag — the automatic
# refresh (force_refresh_access_token) can't be trusted to self-heal (see
# agent-artifacts/context/data-layer.md 2026-12-23: the documented refresh
# endpoint 404s live, cause unconfirmed). Until that's resolved, surface
# failures here so /broker-gate can show a clear "relogin needed" state
# instead of the user discovering it hours later via empty candidates.
_needs_relogin = False


def mark_session_dead() -> None:
    global _needs_relogin
    _needs_relogin = True


def mark_session_healthy() -> None:
    global _needs_relogin
    _needs_relogin = False


def needs_relogin() -> bool:
    return _needs_relogin


def get_access_token() -> str | None:
    """Valid Bearer token for Zebu calls, refreshing from the stored refresh_token
    when the cached/persisted access_token is within 60s of expiry. Returns None
    if no token has ever been issued (user hasn't done the one-time login yet)
    or the refresh_token itself has stopped working."""
    now = time.time()
    with _token_lock:
        if _cached_tok["access_token"] and now < _cached_tok["expires_at"] - 60:
            return _cached_tok["access_token"]
        tok = load_persisted_token()
        if not tok:
            return None
        if now < float(tok["expires_at"]) - 60:
            _cached_tok["access_token"] = tok["access_token"]
            _cached_tok["expires_at"]   = float(tok["expires_at"])
            return tok["access_token"]
        try:
            refreshed  = refresh_access_token(tok["refresh_token"])
            expires_in = int(refreshed.get("expires_in", 3600))
            persist_token(refreshed["access_token"], tok["refresh_token"], expires_in, tok.get("uid"))
            _cached_tok["access_token"] = refreshed["access_token"]
            _cached_tok["expires_at"]   = float(expires_in if expires_in > 10_000_000 else now + expires_in)
            return refreshed["access_token"]
        except Exception as e:
            logging.getLogger(__name__).warning(f"[Zebu] token refresh failed: {e}")
            return None


def update_cached_token(access_token: str, expires_in: str | int) -> None:
    """Make a freshly issued access_token immediately usable in this process,
    without waiting for the in-memory _cached_tok entry to look "expired".

    Bug this fixes (see agent-artifacts/context/data-layer.md, 2026-12-24):
    /zebu/oauth/callback used to call persist_token() (writes SQLite) but
    never touched _cached_tok, the in-memory cache get_access_token() actually
    reads on its fast path. Because expires_at is stored as an absolute
    ~2-months-out timestamp, that cache looks "still valid" for months
    regardless of what happens server-side — so after a manual relogin the
    running process kept serving the *previous* access_token (very likely
    invalidated server-side by the new login) to every Zebu call, silently,
    since a stat != "Ok" response is swallowed with no warning in
    get_market_data()/get_ltp(). Call this right after persist_token() on any
    successful (re)login, same as force_refresh_access_token() already does
    for itself."""
    expires_in = int(expires_in)
    with _token_lock:
        _cached_tok["access_token"] = access_token
        _cached_tok["expires_at"]   = float(expires_in if expires_in > 10_000_000 else time.time() + expires_in)


def force_refresh_access_token() -> bool:
    """Refreshes unconditionally, ignoring the locally cached/persisted
    expires_at — Zebu's own "expires_in" field decodes to ~2 months out, far
    longer than the real server-side session life (session appears to reset
    daily), so get_access_token()'s expiry check alone never catches a dead
    session until a live call fails. Call this on every boot and once daily
    before market open so a stale session gets renewed automatically instead
    of silently producing empty quotes. Returns False if no token has ever
    been issued yet, or the refresh_token itself no longer works — in either
    case a manual /zebu/oauth/login visit is needed."""
    tok = load_persisted_token()
    if not tok:
        return False
    try:
        refreshed  = refresh_access_token(tok["refresh_token"])
        expires_in = int(refreshed.get("expires_in", 3600))
        persist_token(refreshed["access_token"], tok["refresh_token"], expires_in, tok.get("uid"))
        update_cached_token(refreshed["access_token"], expires_in)
        return True
    except Exception as e:
        logging.getLogger(__name__).warning(f"[Zebu] forced token refresh failed: {e}")
        return False


def get_uid() -> str | None:
    """Zebu account uid — needed for the WebSocket auth handshake (not for
    REST calls, which only need the Bearer token)."""
    tok = load_persisted_token()
    return tok.get("uid") if tok else None
