# Context: data-layer

**Files:** `ai_engine/data/websocket_client.py`, `ai_engine/data/tick_buffer.py`, `ai_engine/data/candle_fetcher.py`, `ai_engine/data/instrument_master.py`, `ai_engine/storage/sqlite_store.py`, `ai_engine/storage/parquet_store.py`, `ai_engine/config/credentials.py`, `ai_engine/config/zebu_credentials.py`, `ai_engine/providers/zebu.py`, `ai_engine/providers/fallback.py`, `ai_engine/providers/registry.py`  
**Last updated:** 2026-12-07 (Zebu added as config-selectable primary provider, Angel One as its fallback)

---

## 2026-12-07 — Zebu added as a second MarketDataProvider (config-driven primary/fallback)

**Why:** Direct continuation of the 2026-12-01 incident — Angel One's login endpoint got throttled/blocked for the droplet's IP, taking quote/candle data down even after the non-fatal-startup fix. The user decided to add Zebu (a second broker's API) as a real second data source rather than just tolerating Angel One outages, and to make whichever one is "primary" a config value so it's cheap to flip back. As of this change, **`MARKET_DATA_PROVIDER=zebu` is the default** (primary=Zebu, fallback=Angel One) — set it to `angelone` in `.env` to flip the roles back.

**What changed:**
- `ai_engine/providers/zebu.py` — new `ZebuProvider(MarketDataProvider)`. Auth via Bearer access token from `config.zebu_credentials.get_access_token()`. Quotes via `POST /NorenWClientAPI/GetQuotes` (one token per call — Zebu's API has no batch quote call, unlike Angel One's 50-per-batch). Candles via `TPSeries` (intraday) / `EODChartData` (daily). Symbol mapping: Angel One token → `"SYMBOL-EQ"` (reads `data/instrument_master.json` directly, same convention as `main.py`'s `_live_tradingsymbol`) → looked up in Zebu's own per-exchange master file (`{EXCH}_symbols.txt.zip`, downloaded+cached once/day under `data/zebu_masters/`).
- `ai_engine/providers/fallback.py` — new `FallbackProvider(primary, secondary)`. Tries primary for `get_ltp`/`get_market_data` (secondary fills in tokens the primary didn't return) and `get_candles` (secondary tried only if primary's DataFrame came back empty). Exposes a `get_session()` passthrough for the handful of call sites that need the raw Angel One SDK session object directly.
- `ai_engine/providers/registry.py` — `get_provider()` now constructs `FallbackProvider(primary, secondary)` per `MARKET_DATA_PROVIDER` env var (default `"zebu"`) instead of a bare `AngelOneProvider()`.
- `ai_engine/config/zebu_credentials.py` — new. OAuth2 flow: `build_authorize_url()`, `exchange_code_for_token(code)` (SHA-256 checksum of `client_id+secret_key+code`), `refresh_access_token(refresh_token)`, token persistence in new SQLite table `zebu_oauth_token` (single row), `get_access_token()` (returns cached/persisted token, auto-refreshes within 60s of expiry, returns `None` if never logged in or refresh fails — callers must tolerate `None`, same pattern as `_get_smart()`).
- `ai_engine/main.py` — new `GET /zebu/oauth/login` (redirects to Zebu's hosted login) and `GET /zebu/oauth/callback` (receives `?code=`, exchanges for tokens, persists). `routes/stockRoute.js` + `services/aiService.js` proxy these as `/api/zebu/oauth/login` (built from public `ZEBU_CLIENT_ID` directly in Node, no Python round-trip) and `/api/zebu/oauth/callback` (forwarded to Python, which holds the secret).

**Required `.env` setup (user action, not yet done as of this writing):**
- `ai_engine/.env`: `ZEBU_CLIENT_ID`, `ZEBU_SECRET_KEY`, `ZEBU_REDIRECT_URL` (e.g. `https://tradezen.in/api/zebu/oauth/callback`), optional `ZEBU_ENV=sandbox` (default production `go.mynt.in`; sandbox is `uat.mynt.in`, differences from production undocumented), optional `MARKET_DATA_PROVIDER=angelone` to flip primary back.
- Root `.env` (Node): `ZEBU_CLIENT_ID` (same value, public — not the secret), optional `ZEBU_ENV`.
- In Zebu's MYNT app → Profile → Client Code → API Key: register the redirect URL above and a **Primary IP Address (mandatory)** — the droplet's IP. Unconfirmed whether this is required for sandbox too.
- One-time (cadence unknown — refresh_token lifetime isn't documented by Zebu) manual step: visit `/api/zebu/oauth/login` in a browser, log in with Zebu password+OTP/TOTP, get redirected back. After that, `get_access_token()` refreshes automatically until the refresh_token itself stops working, at which point this step repeats.

**Known caveats:**
- **Zebu's `GetQuotes` has no true exchange-wide total buy/sell quantity** (`tbq`/`tsq` — only in their WebSocket depth feed, not fetched here) and no previous-close field. `ZebuProvider.get_market_data()` (2026-12-10 fix) sums all **5 depth levels** `GetQuotes` does return (`bq1`..`bq5` / `sq1`..`sq5`) for `buy_pct`/`sell_pct` — a materially better approximation than the original level-1-only version, but still capped at L5, not the full book. `pct_change`/`prev_close` stay at 0 (no such field in `GetQuotes` at all). **Not identical to `AngelOneProvider`'s true order-book dominance**, but close enough that dominance-based filtering (e.g. ORB) is a real option on Zebu now, not just a degraded fallback — worth re-evaluating whether to route ORB through `get_provider()` given this.
- **Zebu's per-exchange master file column layout is not officially documented.** The parser in `zebu.py` (`_zebu_master`) guesses comma-or-pipe delimiting and `[symbol, token, ...]` column order from third-party sources, not Zebu's own docs. **Must be verified against a real downloaded file** once working credentials exist — first thing to check if `ZebuProvider` returns nothing.
- **This does NOT touch the ORB engine** (`stock_intraday.html` / `stock_intraday_simulator.html`'s `_orb_raw_quotes`, `_orb_capture_sync`, `_orb_trigger_poll_sync`) — those call the raw Angel One session directly (`_get_smart()`), bypassing `get_provider()` entirely, by design (unchanged from before). ORB candidate scanning is still 100% Angel-One-dependent regardless of `MARKET_DATA_PROVIDER`. Same for live order placement (`_live_place_order_sync`'s `placeOrder` call) — LTP lookup goes through `get_provider()` (so it does get the fallback), but the actual order still only ever goes to Angel One.
- Zebu quotes are one-token-per-call with no documented batching — `get_ltp`/`get_market_data` over large token lists (e.g. a 500-stock universe) will be far slower and more rate-limit-prone via Zebu than Angel One's 50-per-batch. Not an issue for the current call sites (all small token counts) but would be if ORB scanning were ever routed through this path.

---

## 2026-12-01 — Startup no longer hard-crashes when Angel One is unreachable

**Why:** Production incident — Angel One's login endpoint (`apiconnect.angelbroking.com`) started silently dropping TCP connections (plain connect-timeout, no response at all) from the droplet's IP, most likely a WAF throttle/block triggered by PM2's crash-restart loop repeatedly retrying the same blocking login call every ~9s. Since `lifespan()` called `get_smart_api()` directly with no try/except, every failed login crashed the entire FastAPI app — taking down every tool page, not just the broker-dependent ones — and the restart loop kept re-triggering the same block.

**What changed (`ai_engine/main.py`, `lifespan()`):**
- `smart = get_smart_api()` → `smart = _get_smart(force=True)`. `_get_smart()` (already existed, used everywhere else in the codebase as `smart or _get_smart()`) catches the login exception internally and returns `None` instead of raising — `lifespan` now just logs a warning and continues with `smart = None`. Every other call site already tolerates `smart is None` by re-attempting `_get_smart()` on demand, so no downstream change was needed.
- `im.load()` (downloads from `margincalculator.angelbroking.com` when the local cache file isn't from today — a second, separate Angel One dependency at boot) wrapped in try/except for the same reason.
- The Angel One `getCandleData` OHLC fallback later in `lifespan` was already defensively wrapped per-attempt (`except Exception: continue`), so `smart is None` there just fails every attempt and falls through to the existing "CPR will show N/A" warning — no change needed.
- **2026-12-07 follow-up fix:** the first deploy of this change still crashed on a *different*, unguarded call further down in `lifespan`: `smart.ltpData("NSE", "NIFTY", SPOT_TOKEN)` → `AttributeError: 'NoneType' object has no attribute 'ltpData'` → `Application startup failed. Exiting.`. This whole block (NIFTY LTP → option chain → ATM tokens → `SignalEngine` init → websocket thread start) had never needed a None-check before, because any broker-login failure used to crash `lifespan` long before reaching it. Now that `smart = None` is a reachable state, this block is wrapped in its own try/except too (raises immediately if `smart is None`, logs a warning, skips the whole block). `signal_engine`/`chain_map` fall back to their existing module-level defaults (`None`/`[]`) — `signal_loop()` already tolerates `signal_engine is None`. **Lesson: any other direct `smart.<method>()` call inside `lifespan` not already behind a try/except is a latent crash site now that `smart` can be `None` at boot — check for more if another "Application startup failed" with an `AttributeError: 'NoneType'` shows up.**

**Known caveat / open issue:** The whole app still depends on a single personal Angel One account for all live data/orders (see [[project_data_provider_migration]] in memory — paused plan to move to TrueData). This fix only prevents a broker-side outage/throttle from taking the *entire site* down; broker-dependent features (quotes, candidates, live orders) still degrade/fail during an outage — that's inherent to the single-account design, not something this fix addresses.

---

## Purpose

Handles all data ingestion: live WebSocket ticks from AngelOne SmartAPI, historical candle fetch (with SQLite caching), instrument master (option chain tokens), and report/profile persistence.

---

## Credentials (`config/credentials.py`)

```python
get_smart_api()  # Returns authenticated SmartConnect instance (raises on failure)
_get_smart(force=False)  # main.py — safe wrapper: catches the exception, returns None instead of raising, re-auths every 8h (_SMART_TTL) or on demand
```

- Reads `API_KEY`, `CLIENT_ID`, `PIN`, `TOTP_SECRET` from `ai_engine/.env`
- Generates TOTP automatically via `pyotp`
- Raises `ValueError` at import time if any env var is missing (this one still *is* fatal — no `.env` means no credentials to retry with, unlike a transient network failure)
- `main.py` lifespan startup now calls `_get_smart()`, not `get_smart_api()` directly — see 2026-12-01 entry above. A missing `.env` still fails at import time regardless.

---

## WebSocket Client (`data/websocket_client.py`)

```python
start_websocket(smart, tokens, market_state)
```

- Subscribes two feeds on `SmartWebSocketV2`:
  - **NFO options** — mode 3 (full quote: price, OI, volume, top-5 depth), `exchangeType: 2`
  - **NIFTY spot** — mode 1 (LTP only), `exchangeType: 1`, token `26000`
- All ticks route to `market_state.update(message)` — MarketState owns all parsing
- Auto-reconnects on close: recursive `start_websocket()` call after 3-second sleep
- `tokens` list is built from `InstrumentMaster` at startup — ATM CE+PE tokens for the nearest expiry

---

## Tick Buffer (`data/tick_buffer.py`)

File is nearly empty (1 line). Tick buffering/aggregation logic lives in `core/market_state.py` instead.

---

## Candle Fetcher (`data/candle_fetcher.py`)

```python
fetch_candles(smart, symbol_token, exchange, interval, from_date, to_date, use_cache=True) -> pd.DataFrame
```

Returns DataFrame with columns: `DateTime, Open, High, Low, Close, Volume` sorted ascending.

**Pagination** — AngelOne `getCandleData` has hard row limits per call:

| Interval | Max days per call |
|---|---|
| ONE_MINUTE | 30 |
| FIVE_MINUTE | 100 |
| FIFTEEN_MINUTE | 200 |
| ONE_HOUR | 400 |
| ONE_DAY | 2000 |

Auto-paginates with overlapping chunk deduplication by `DateTime` string.

**Cache flow:**
1. Check SQLite `candle_cache` — if hit, return immediately (no API call)
2. If miss, call API with pagination, write to SQLite, return DataFrame
3. `INSERT OR REPLACE` — repeated fetches for the same candle overwrite cleanly

**Timestamp format:** Angel One returns ISO timestamps (`2025-04-23T09:15:00+05:30`); fetcher strips to `"YYYY-MM-DD HH:MM"` (IST string, no timezone info).

---

## Instrument Master (`data/instrument_master.py`)

```python
class InstrumentMaster:
    load()                          # downloads or loads from file cache
    reload()                        # force re-download ignoring cache
    get_nearest_expiry()            # nearest future expiry string
    get_upcoming_expiries(n=4)      # next n expiry strings
    get_atm_options(ltp)            # {expiry, atm_strike, ce, pe} dicts
    get_atm_tokens(smart)           # returns (ce_token, pe_token) strings
    get_option_chain(ltp, range_size=5, expiry=None)  # list of {strike, ce, pe}
    get_nifty_futures_token()       # nearest NIFTY FUTIDX token (reads raw JSON)
```

- Source: `https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json`
- Cached to `data/instrument_master.json` — redownloaded if file is from a previous calendar day
- After load, filters to NIFTY OPTIDX NFO only — `self.data` contains only NIFTY options
- Strike prices: raw JSON stores `strike * 100` (integer paise); `.normalize()` divides by 100
- Expiry format: `DDMMMYYYY` uppercase (`"22MAY2025"`) — sort by `datetime.strptime`, never lexicographic
- `get_nifty_futures_token()` reads the raw unfiltered JSON (because `self.data` only has OPTIDX)

---

## SQLite Store (`storage/sqlite_store.py`)

DB path: `storage/tradezen.db` (relative to `sqlite_store.py`)

**Tables:**

| Table | Key | Purpose |
|---|---|---|
| `candle_cache` | `(symbol_token, exchange, interval, datetime)` UNIQUE | OHLCV candle cache |
| `daily_reports` | `date` PRIMARY KEY | Trade reports (one per day) |
| `market_profile_cache` | `(symbol_token, exchange, date, tick_size)` UNIQUE | Computed TPO profiles |

**Key functions:**

```python
get_conn() -> sqlite3.Connection          # opens DB, creates tables if needed
get_cached_candles(conn, ...)             # SELECT by range, returns Row objects
insert_candles(conn, ..., rows)           # INSERT OR REPLACE, commits
upsert_report(conn, date, data: dict)     # INSERT OR REPLACE daily_reports; returns generated_at
delete_report(conn, date) -> bool         # DELETE by date; returns True if row existed
list_reports(conn)                        # SELECT all, ordered by date DESC
get_report(conn, date)                    # SELECT single report by date
get_cached_profile(conn, ...)             # SELECT profile_json → json.loads
upsert_profile(conn, ...)                 # INSERT OR REPLACE market_profile_cache
```

**Report data:** stored as JSON blob in `data` column. `list_reports` and `get_report` `**json.loads(row["data"])` onto the returned dict.

**Generating a report for the same date overwrites** — `INSERT OR REPLACE` semantics. No history of regenerations is kept.

---

## Parquet Store (`storage/parquet_store.py`)

File is nearly empty (1 line). Parquet storage was planned but not implemented — yfinance data is used directly from memory in `swing_analyzer.py` and `ema_scenario` routes.

---

## Known Caveats

- `candle_fetcher.py` cache uses string range matching (`datetime >= from_date`) — **any** cached row inside the range counts as a hit, and only those rows are returned. A wider range than what's cached, or a day cached mid-session, comes back partial with no API call. Callers that need the current session pass `use_cache=False`.
- `fetch_candles(..., write_cache=False)` (added 2026-09-22 for Delta Matrix) skips the SQLite write. Use it for an in-progress session so partial-day rows never land in the cache — the ORB backtest (`use_cache=True`, whole day) would later read them as a full day. Other intraday callers (`/market-profile/live`, ORB scan) still write partial rows; not yet changed.
- `InstrumentMaster.get_upcoming_expiries()` uses string lexicographic sort — **BUG if not fixed**: `"01MAY2026" < "24APR2026"` lexicographically. The code comment warns about this and uses `datetime.strptime` sort key.
- `tick_buffer.py` and `parquet_store.py` are stub files — don't reference them for actual logic.
- TOTP regenerates on every `get_smart_api()` call. Sessions are not cached — each startup logs in fresh.
- SQLite `get_conn()` calls `_ensure_tables()` on every connection open — safe but slightly redundant at high call rates.
