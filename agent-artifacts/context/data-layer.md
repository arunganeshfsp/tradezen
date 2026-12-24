# Context: data-layer

**Files:** `ai_engine/data/websocket_client.py`, `ai_engine/data/zebu_websocket_client.py`, `ai_engine/data/tick_buffer.py`, `ai_engine/data/candle_fetcher.py`, `ai_engine/data/instrument_master.py`, `ai_engine/storage/sqlite_store.py`, `ai_engine/storage/parquet_store.py`, `ai_engine/config/credentials.py`, `ai_engine/config/zebu_credentials.py`, `ai_engine/providers/zebu.py`, `ai_engine/providers/angel_one.py`, `ai_engine/providers/fallback.py`, `ai_engine/providers/registry.py`  
**Last updated:** 2026-12-24 (fixed `pct_change` always being 0.0 for Zebu quotes, which silently broke every ORB-SIM "move >= X%" filter)

---

## 2026-12-24 — `pct_change` was always 0.0 for Zebu quotes, silently rejecting every stock from any "move >= X%" filter

**Why:** After the previous two fixes (no-quote 15→0 confirmed working), the user's manual scans still returned 0 candidates. Logs showed `rejected: ... move 121` out of a 217-stock pool where `price 96` + `move 121` = 217 — literally every stock, zero survivors. Traced to a gap already documented in this file's own header comment: Zebu's `GetQuotes` response has no field `get_market_data()` ever mapped to `pct_change`/`prev_close` on `MarketSnapshot` — both silently default to `0.0` (see `providers/base.py`'s dataclass defaults). `_orb_capture_sync()`'s move filter (`abs(q.get("change_pct", 0)) < min_chg`) is therefore always true for any `min_chg > 0`, rejecting every Zebu-quoted stock regardless of real movement — the ORB-SIM sessions that looked like they worked (e.g. `strat_day_range_reversal`, `move>=0.0%`) only did because their threshold was literally 0, making the broken filter a no-op.

**What changed:** `providers/zebu.py`'s `get_market_data()` now computes `prev_close`/`pct_change` from GetQuotes' `"c"` field: `pct_change = (ltp - prev_close) / prev_close * 100`.

**Caveat — not fully confirmed:** `"c"` is unlabeled in every Noren/Shoonya API doc found (checked profitmax.profitmart.in, Shoonya's own GitHub README and shoonya.com/api-documentation/get-quotes — none label it, it just sits in the response example where a previous-close value would belong). This is the best available answer, not a confirmed one. Verify against a live scan: if `pct_change` values look sane (small, plausible %, not wildly off) across a batch, it's working; if everything still filters to 0 or produces absurd percentages, `"c"` isn't previous close and this needs a different field or a fallback (e.g. deriving prev_close from the daily candle fetch instead). Worst case if wrong: same `0.0` behavior as before, not a new failure mode (code only sets `pct_change` when `"c"` parses as non-zero).

---

## 2026-12-24 — manual Zebu relogin left the process serving the *previous* (likely dead) access_token, causing a total silent quote outage

**Why:** User reported "Scan Now" on `stock_intraday_simulator.html` returning 0 candidates. Logs showed `rejected: no-quote 15` for a pool where the exact same universe had `no-quote 0` six minutes earlier (no restart in between, confirmed via a single `[registry] provider initialised` line). Traced it to `get_access_token()`'s in-memory `_cached_tok` cache: `_cached_tok["expires_at"]` is an absolute ~2-months-out timestamp (see the 2026-12-23 entry on Zebu's `expires_in` field), so once cached, `get_access_token()`'s fast path (`now < _cached_tok["expires_at"] - 60`) stays "valid" for months regardless of what happens to that token server-side. Between the two captures, the user did a manual relogin (`[Zebu] OAuth login successful — token persisted` at 04:20:37) — `/zebu/oauth/callback` called `persist_token()` (writes SQLite) but never touched `_cached_tok`, so the running process kept serving the *old* access_token (very likely invalidated server-side the moment the new login issued a new one — a common single-active-session broker behavior) to every subsequent Zebu call. A `stat != "Ok"` response from Zebu on a dead token is swallowed silently in `get_market_data()`/`get_ltp()` (no warning logged) — which is exactly why there was zero evidence of this in the logs beyond the rejection counts themselves.

Ruled out first: the Angel One instrument master file dependency (`zebu.py`'s `_angel_symbol()` reads `data/instrument_master.json`) — confirmed via live check (`ls`/`stat`/loading it) that the file is stale (Nov 30) but structurally valid with 160,872 entries, and unchanged in mtime throughout this incident, so it wasn't a factor. Also confirmed `im.load()`'s repeated `asyncio.wait_for(..., timeout=10)` timeouts at startup are a known loose end (see caveat below) but not the cause here.

**What changed:**
- `ai_engine/config/zebu_credentials.py` — new `update_cached_token(access_token, expires_in)`, extracted from the cache-update logic already in `force_refresh_access_token()` (now calls this helper instead of duplicating it inline).
- `ai_engine/main.py` (`/zebu/oauth/callback`) — now calls `update_cached_token(tok["access_token"], expires_in)` immediately after `persist_token()`, so a manual relogin takes effect in the running process instantly instead of only on the next restart or scheduled refresh.

**Caveat (separate, unresolved, noted for later):** `im.load()`'s `asyncio.wait_for(..., timeout=10)` at startup only abandons the *await* — the underlying `requests.get(..., timeout=60)` in `instrument_master.py`'s `_download()` keeps running in its executor thread regardless (Python threads can't be cancelled), writing non-atomically (`open(DATA_FILE, "w"); json.dump(...)`) if it ever does complete. Not the cause of this incident (file never actually got rewritten), but still a latent risk if Angel One's static-file host ever responds in the 10–60s window — a background write could land while something else is mid-read. Not fixed yet; flagging for whoever next touches instrument master loading.

---

## 2026-12-24 — `_get_smart()`/`_get_live_smart()` (`ai_engine/main.py`) were re-attempting Angel One login on every call during an outage, not just once

**Why:** During a 2026-12-24 morning restart, Angel One's login endpoint timed out (`ConnectTimeoutError`). The user noticed 3 separate `loginByPassword` attempts within about a minute of each other in the logs, even though Zebu is primary and Angel One should only be touched as a fallback. Root cause: `_get_smart()` only recorded a *successful* login in `_smart_auth_ts` — a failed attempt left `smart` as `None` and `_smart_auth_ts` untouched, so every independent call site that needs a session during startup (the explicit `force=True` startup call, the instrument-master refresh, the Futures OI baseline fetch, the Zebu→Angel One signal-engine fallback) saw `smart` falsy and triggered its own fresh network login instead of reusing "it just failed a few seconds ago." Angel One's API is already policy-sensitive about single-account usage (see the data-provider-migration plan), so repeat login hammering during any outage is a real risk (possible rate-limiting/lockout), not just wasted startup time.

**What changed:** added `_smart_fail_ts` / `_live_smart_fail_ts` + `_SMART_FAIL_BACKOFF = 120` (seconds). A failed login now sticks for 2 minutes — any non-forced caller in that window gets `None` immediately instead of dialing out again. `force=True` (the explicit startup call) still always tries once; it's the unforced lazy-retry call sites that now back off.

**Caveats:** 120s is a judgment call, not from any Angel One documentation (none seen on login rate limits) — if outages are longer than that, callers will still retry once per 2-minute window, which is intentional (eventual recovery) but worth knowing if this needs tuning later.

**Same day, same bug found in a second place:** `providers/angel_one.py`'s `AngelOneProvider._session()` has an identical instance-level version of the same gap — it's the session used when Angel One is the *fallback* `MarketDataProvider` (candles/quotes via `FallbackProvider`), separate from the `main.py` globals above. A live log showed `[AngelOne] auth failed` firing again during an ORB-SIM candle-fetch cycle that fell back from Zebu, confirming it hits the same unthrottled-retry pattern. Added the identical fix: `self._fail_ts` + module-level `_FAIL_BACKOFF = 120`, checked in `_session()` before attempting a real login. Both this and the `main.py` fix should be treated as one logical change — if `_FAIL_BACKOFF`/`_SMART_FAIL_BACKOFF` ever needs retuning, change both.

---

## 2026-12-23 — Zebu session was dying overnight; added forced token refresh at startup + daily 08:30 IST

**Why:** Twice now, Zebu's session went dead overnight (daily reset on their end, typical for Indian broker trading APIs) and the app kept running on the dead session all morning producing zero quotes / zero ORB-SIM candidates — only discovered hours later by reading logs, not surfaced anywhere. Root cause: `get_access_token()` in `config/zebu_credentials.py` only refreshes via the stored `refresh_token` when the *locally tracked* `expires_at` looks close to expiry — but Zebu's own `expires_in` field decodes to ~2 months out (see the 2026-12-10-era comment already in that file), nowhere close to Zebu's real overnight session reset. So the local check always says "still fine" and refresh never fires until a live call already fails (e.g. `SearchScrip returned nothing`, or `Expecting value: line 1 column 1` from an empty/invalid-session response body). On top of that, the second occurrence was partly self-inflicted: the droplet got restarted (OOM-crisis recovery, see the Dec-22/23 VS Code-orphan-process incident, unrelated to this code) without redoing the manual Zebu login first, so the app booted straight onto an already-dead session with no automatic recovery path at all.

**What changed:**
- `ai_engine/config/zebu_credentials.py` — new `force_refresh_access_token() -> bool`. Ignores the (unreliable) locally-cached expiry entirely and unconditionally calls `refresh_access_token()` with the persisted `refresh_token`, then persists + caches the result. Returns `False` if there's no token on record yet, or if the refresh_token itself no longer works (either case still needs a manual `/zebu/oauth/login` visit). Also added a module-level `import logging` (was being imported inline inside `get_access_token()`'s except block) since the new function needs it too.
- `ai_engine/main.py` — `force_refresh_access_token()` is now called twice, both non-fatal (logged, never raises past the try/except):
  - Once in `lifespan()` at every boot, right before the Zebu/Angel One signal-engine startup branch — so a server restart at any time of day always tries to renew the session first instead of silently running on whatever was last persisted.
  - Once daily inside the existing `_daily_instrument_refresh()` 08:30 IST pre-market loop, for the case where the process stays up continuously across midnight without restarting.

**Caveats / what's still unverified:**
- This assumes Zebu's `refresh_token` itself survives the overnight session reset (only the `access_token` resets, which is the normal OAuth2 model). That's the actual untested assumption — if Zebu invalidates the `refresh_token` too every night, these calls will just fail loudly (`[Zebu] token refresh failed at startup`) and a manual `/zebu/oauth/login` visit will still be needed daily.
- **Update, same day — tried and still failing, needs Zebu support, not more guessing:** the very first live test (05:09:08, right after the 04:58 manual relogin) failed — `[Zebu] forced token refresh failed: Expecting value: line 1 column 1 (char 0)` — `RefreshToken` returned a non-JSON body, even though the access_token from that same recent login was working fine for real calls seconds later. First guess: added a `sha256(client_id+secret+refresh_token)` checksum (mirroring sibling `GenAcsTok`, which does need one) plus a diagnostic (`resp.json()` wrapped in try/except, raising with `resp.status_code` + `resp.text[:300]` on decode failure). Next live attempt with the checksum: **still failed**, now showing the real cause — `RefreshToken returned non-JSON (status 404): 'Could not find a matching route'`. A 404 is routing-level, so the checksum was never the issue. Looked up Zebu's OAuth docs (an unofficial third-party mirror, `zebumyntapi.web.app` — not Zebu's own site) — its "Token Refresh" section documents exactly `POST https://go.mynt.in/NorenWClientAPI/RefreshToken` with `jData={"refresh_token": ...}`, no checksum, which is what the *original* code already had before this round of changes. Reverted the checksum to match that documentation, but **the 404 itself remains unexplained** — either this account/API tier doesn't have the route provisioned, or the third-party docs are stale/wrong. Two wrong guesses on this one call is enough; this needs confirmation from Zebu/MYNT support (ask them directly for the correct refresh-token call, or for their official Python/Node sample if one exists) rather than a third blind path guess. Until that's resolved, daily refresh will keep failing loudly (`[Zebu] token refresh failed at startup` / `... (daily pre-market)`) and a manual `/zebu/oauth/login` visit each trading day is still required — the real win so far is that this failure is now loud and immediate instead of silently producing hours of empty candidates.
- Doesn't change anything else about per-request token usage (`_headers()` in `zebu.py` still calls `get_access_token()` fresh each time) — this only adds two extra *proactive* refresh points, it doesn't add reactive retry-on-failure mid-request. If the token somehow dies mid-day between the two scheduled refreshes, calls will still fail until the next of the two fires.
**2026-12-23, later same day — visible "needs relogin" state, since auto-refresh can't be trusted yet:**

Given the refresh endpoint's live 404 (above) and real doubt about whether Zebu's OAuth flow even supports refresh at all, the user's call was: stop chasing the auto-refresh endpoint for now, and instead make a failure impossible to miss by surfacing it on `/mgmt/broker-gate.html` (the existing primary/secondary broker switch page) rather than requiring a log grep.

**What changed:**
- `ai_engine/config/zebu_credentials.py` — added an in-memory `_needs_relogin` flag with `mark_session_dead()` / `mark_session_healthy()` / `needs_relogin()`. Deliberately in-memory only (resets on restart) — this reflects "is the currently-running process's session known to be dead," not a persisted historical record.
- `ai_engine/main.py` — three call sites now toggle it: the startup force-refresh block and the daily 08:30 IST force-refresh block (`mark_session_dead()` on failure / `mark_session_healthy()` on success), and `/zebu/oauth/callback` (`mark_session_healthy()` on a successful manual login, for instant feedback without waiting for the next scheduled refresh attempt). The `/broker-gate` endpoint now returns `"zebu": {..., "needs_relogin": ...}`.
- `public/mgmt/broker-gate.html` — added a "Session healthy" status dot (green only when a token exists *and* `needs_relogin` is false) and a red alert box that appears only when `needs_relogin` is true, right above the existing "Re-run Zebu login" button, so the fix is one click away from the warning itself.

**Caveats:**
- This only catches the two *proactive* scheduled refresh attempts, not a live call failing mid-day between them (same limitation as the auto-refresh feature itself — no reactive retry wired into `zebu.py`'s per-request calls).
- This is a visibility fix, not a functional one — it doesn't reduce how often a manual login is actually needed, it just makes the need obvious on a page the user already visits, instead of silently producing empty candidates for hours. The underlying question (does Zebu's OAuth even support refresh, and if so what's the real endpoint) is still open — see the entry above.

**2026-12-24 — same banner extended to the actual daily-use pages, not just the admin broker-gate:** the user confirmed the session died again overnight (`[Zebu] token refresh failed at startup`) and reported seeing no alert — because the banner above only exists on `/mgmt/broker-gate.html`, an admin tool the user doesn't open day-to-day. Verified the backend itself was correct first (`curl /broker-gate` → `needs_relogin: true`), then asked where the user actually looks each morning and extended the same mechanism there instead of guessing.

**What changed:** added an identical `#zebuRelogBanner` (red, "⚠ Zebu session expired — live data may be stale until you relogin." + a "Relogin →" link to `/api/zebu/oauth/login`) to the three pages the user actually works from:
- `public/stock_intraday_matrix.html` — checked in `boot()`, polled every 60s.
- `public/stock_intraday_simulator.html` — checked at the bottom "Boot" block alongside `loadState()`/`startPolling()`, polled every 60s.
- `public/trade_flow.html` — reuses the existing `.notif-banner` show/hide pattern (plain `style.display = 'flex'|'none'`, no dismiss-and-remember since this isn't optional like the notification prompt); checked inside the existing `DOMContentLoaded` boot sequence, polled every 60s.

Each page's check is a standalone `_checkZebuSession()` that `fetch('/api/broker-gate')`s and toggles the banner off `d.zebu.needs_relogin` — no shared JS file, since `theme.js` runs on all ~25 public/marketing pages and a broker-session alert doesn't belong on those. If more pages need this later, consider centralizing then rather than copy-pasting a fourth time.

---

## 2026-12-23 — `GetOptionChain` "NIFTY is Invalid Trading Symbol" bug fixed: `tsym` needs a real NFO contract, not the bare underlying name

**Why:** `get_option_chain("NFO", "NIFTY", ltp, count=5)` always passed the literal string `"NIFTY"` as `tsym`, but NFO has no contract whose trading symbol is just the underlying name — only dated option/futures contracts. The diagnostic added earlier the same day (logging up to 15 `SearchScrip` candidate rows at WARNING on failure) confirmed this live: the candidates returned were real NFO rows (`NIFTY29DEC26F`, `NIFTYFPI29DEC26C720`, etc.) but none matched the bare `"NIFTY"` passed in. Checked the Noren-platform API docs directly (profitmax.profitmart.in/ApiDocs — same backend Zebu/MYNT runs on): `tsym` is documented as "Trading symbol of any of the option or future. Option chain for that underlying will be returned." — i.e. GetOptionChain wants *any* real contract symbol for the underlying as a seed, not the underlying's name itself.

**What changed:**
- `ai_engine/providers/zebu.py` — new `nifty_near_future_tsym()`, parallel to the existing `nifty_index_token()`. Calls `search_scrip("NFO", "NIFTY")`, filters to rows where `instname == "FUTIDX"` and `symname == "NIFTY"` (the same search also returns NIFTYFPI/NIFTYNXT50 futures, which must be excluded), picks the nearest expiry by parsing `exd` (`"DD-MON-YYYY"`), and returns that row's `tsym` (e.g. `"NIFTY29DEC26F"`). Cached per instance like `nifty_index_token()`.
- `ai_engine/main.py` (`_start_zebu_signal_engine()`) — now calls `zebu.nifty_near_future_tsym()` and passes that as the `tsym` to `get_option_chain()` instead of the literal `"NIFTY"`; raises (non-fatal, falls back to Angel One) if that resolution fails too.

**Confirmed live** (10:38:25 IST, same-day restart): `[Zebu] NIFTY near-future tsym resolved: NIFTY29DEC26F` → `🎯 ATM Tokens (Zebu) → CE: 64037 PE: 64038` → Zebu-WS authenticated and subscribed to the resolved CE/PE + spot tokens. The Zebu signal engine now starts successfully end-to-end instead of falling back to Angel One.

**Caveats:**
- The diagnostic fallback inside `get_option_chain()` (logs `SearchScrip` candidates on failure) was left in place — harmless, kept as a safety net for any future contract-symbol surprises (e.g. BANKNIFTY, other underlyings if ever added).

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

## 2026-12-10 — AI Signal engine ported to Zebu (option chain + live feed)

**Why:** The AI Signal engine (`SignalEngine` → `trade_flow.html`/`ai_signal.html`/`fno_signal.html`) was the one remaining Angel-One-only subsystem — it calls `smart.ltpData`/`im.get_option_chain`/`im.get_atm_tokens` and Angel One's own websocket directly in `lifespan()`, bypassing `get_provider()` entirely, so it went dark whenever Angel One was unreachable even with Zebu healthy. User's stated direction: slowly deprecate Angel One, starting here. Confirmed feasible by downloading and reading the actual `myntapi` PyPI package source (not just docs) — Zebu genuinely has both a live WebSocket feed and a direct `/GetOptionChain` endpoint, contrary to what the 2026-12-07 entry assumed.

**What changed:**
- `providers/zebu.py` — added `search_scrip()`, `nifty_index_token()` (resolves the NSE index token via `/SearchScrip`, since the EQ-only symbol-master download doesn't cover it), `get_option_chain()` (`POST /GetOptionChain` — Zebu resolves ATM±count strikes server-side, unlike Angel One where we build this from a locally downloaded instrument master), and `ltp_by_zebu_token()` (quote lookup by a token already in Zebu's own numbering, as opposed to `get_ltp`/`get_market_data` which take an Angel One token and translate it).
- `providers/base.py` — `MarketSnapshot` gained `vwap` (from the earlier same-day entry below).
- `data/zebu_websocket_client.py` — new. Replicates Zebu's Noren WebSocket protocol directly (`wss://go.mynt.in/NorenWSAPI/`, auth handshake, `tk`/`tf`/`dk`/`df` message types) — verified against the real `myntapi` package source, not just summarized docs. We don't depend on that package; same as the REST calls in `zebu.py`, this just replicates the wire protocol with a plain `websocket.WebSocketApp`. Merges `tf` delta ticks onto the last full snapshot per token before translating (Angel One's own feed always sends full depth per tick; Noren's split tk/tf model doesn't), then feeds the same shared `MarketState.update()` the Angel One path uses — `SignalEngine` itself didn't need to change.
- `main.py` — new `_start_zebu_signal_engine()`, tried first in `lifespan()` when `get_primary_name() == "zebu"`; falls back to the existing Angel One path (unchanged) on any exception or `False`. Builds `chain_map` in the same `{"strike", "ce", "pe"}` row shape `InstrumentMaster.get_option_chain()` (Angel One) produces, so downstream consumers don't care which broker built it.
- `config/zebu_credentials.py` / `storage/sqlite_store.py` — `zebu_oauth_token` gained a `uid` column (migrated via `_migrate_zebu_uid`, existing rows get `uid=NULL` until the next login) — needed for the WebSocket auth handshake, which REST calls didn't need. New `get_uid()` accessor. **Requires one re-login** (`/mgmt/broker-gate.html` → "Re-run Zebu login", or `/api/zebu/oauth/login` directly) after deploying this, so `uid` gets populated — the signal engine falls back to Angel One until that's done.

**Known caveats — needs a market-hours live smoke test, not yet done:**
- Zebu's `/GetOptionChain` response field names (`exch`/`tsym`/`token`/`optt`/`strprc`) and the `tradingsymbol` parameter's expected format (bare underlying name like `"NIFTY"` vs. a specific futures contract symbol) are from third-party docs, not a verified live call.
- The WebSocket tick field names (`lp`, `v`, `oi`, `bq1`..`bq5`, `sq1`..`sq5`, `ft`) match the same convention our own REST `GetQuotes` parsing already relies on and the general Noren-platform convention, but haven't been confirmed against an actual live message either. Check `[Zebu-WS]`-tagged logs on the first live run during market hours.
- `nifty_index_token()`'s match on `instname`/`tsym` to identify the index row among `SearchScrip` results is a best guess — logs every candidate row it saw if it can't confidently match, specifically so this is easy to diagnose.
- Backtest (`_orb_backtest_sync`) and the single-trade candle chart endpoint remain Angel-One-only (unrelated to this change — see the ORB entry below).

## 2026-12-22 — Fixed: ORB simulator/matrix showed zero candidates with Zebu primary

**Why:** `stock_intraday_simulator.html` / `stock_intraday_matrix.html` showed 0 candidates for every universe, every scan time — "no-quote" rejections for 100% of stocks, with zero `[Zebu]`/`[Fallback]` log lines anywhere. Traced live via `pm2 logs` + a direct SQLite read on the server (no `sqlite3` CLI installed — used `python3 -c "import sqlite3..."` instead).

**Root cause 1 (the actual blocker):** `ZebuProvider._zebu_master()` in `providers/zebu.py` parsed the downloaded NSE symbol-master CSV assuming `column[0]=symbol, column[1]=token`. The real file format (confirmed live) is `Exchange,Token,LotSize,Symbol,TradingSymbol,Instrument,TickSize` — e.g. `NSE,2885,1,RELIANCE,RELIANCE-EQ,EQ,0.1,`. So `column[0]` is always the literal string `"NSE"` (the exchange, not a symbol) and the Angel-One-compatible symbol (`RELIANCE-EQ`) is actually at index 4 (`TradingSymbol`). Every row was overwriting the same bogus `"NSE"` key, so the mapping dict ended up with one garbage entry and **every real lookup (`_zebu_token`) silently returned `None`** — `get_market_data()`'s loop does `if not ztok: continue` with no logging at all, which is why this produced zero error/warning lines anywhere. Fixed to read `token = parts[1]`, `symbol = parts[4]`.

**Root cause 2 (latent, didn't block this bug but would've eventually):** `config/zebu_credentials.py`'s `persist_token()` computed `expires_at = now + expires_in`, assuming Zebu's OAuth `expires_in` field is a relative duration (seconds-to-live), like most OAuth providers. Live data showed otherwise — a stored `expires_at` decoded to year 2084. Back-calculating: the `expires_in` value Zebu actually sent decoded to `2027-02-26`, i.e. **Zebu's `expires_in` is already an absolute epoch timestamp**, not a duration — adding `now` to it nearly doubled it. Fixed by treating any `expires_in > 10_000_000` as already-absolute (both in `persist_token` and in the refresh path's in-memory cache update in `get_access_token()`). Practical effect of the old bug: `get_access_token()` would never trigger a refresh (thought the token was valid until 2084), silently serving a stale access_token forever once the real (several-weeks-out) Zebu expiry actually passed — worth knowing if Zebu quotes ever start failing again with an auth-looking symptom.

**Root cause 3 (the second actual blocker — fix 1 alone wasn't enough):** After fixing root cause 1, candidates were *still* all "no-quote" with the symbol mapping confirmed correct end-to-end (verified `_angel_symbol()`'s source file and `_zebu_master()`'s source file both resolve `RELIANCE` → token `2885` correctly). Every REST call in `providers/zebu.py` (`search_scrip`, `get_option_chain`, `ltp_by_zebu_token`, `get_ltp`, `get_market_data`, `get_candles`'s `TPSeries` call) hardcoded `"uid": ""` in the request body instead of the authenticated account's real uid. Per the Noren API convention (verified earlier from the actual `myntapi` package source — see the 2026-12-10 signal-engine entry below), `uid` ties the request to the session; sending it empty makes Zebu reject the call at the business-logic level (`stat: "Not_Ok"`) while still returning HTTP 200 — and the code's `if d.get("stat") != "Ok": continue` swallows that silently, with no log line, matching the exact symptom (0 candidates, zero `[Zebu]` warnings anywhere). Fixed by importing `get_uid` from `config.zebu_credentials` and substituting `{get_uid() or ""}` for all 6 hardcoded `"uid": ""` occurrences.

**Known caveat:** `providers/zebu.py`'s `_MASTER_DIR = os.path.join("data", "zebu_masters")` is a relative path (depends on process CWD, not file location) — happened to resolve correctly in production (`ai_engine/data/zebu_masters/`) but is fragile if the process is ever launched from a different working directory.

## 2026-12-22 — Found the *actual* startup 3-min delay: it's `im.load()`, not Zebu, and it blocked startup regardless of primary broker

**Why:** Initially diagnosed the "~3 min to populate after restart" complaint as Zebu's un-batched `GetQuotes` loop (see the entry below this one — that fix is still valid and worth keeping). Live `pm2 logs` from a real restart showed the actual gap is earlier and bigger: exactly ~180.1s between `⚠️ SmartAPI login failed at startup` and `⚠️ Instrument master load failed` — both logged in `main.py`'s `lifespan()`, with nothing else in between but `im.load()`. Reproduced identically on two separate restarts (180.126s and 180.118s), which is too precise to be ordinary network jitter.

**Root cause:** `data/instrument_master.py::_download()` calls `requests.get(URL, timeout=60)` against `margincalculator.angelbroking.com` — a host confirmed unreachable from this droplet (same long-standing Angel-One-IP-block situation as the 2026-12-07 entry above, still true today: `Failed to establish a new connection: [Errno 101] Network is unreachable`). The catch: `requests`'/`urllib3`'s `timeout=` parameter bounds the *connect* and *read* phases only — it does **not** bound DNS resolution (`socket.getaddrinfo()` runs before the timeout-guarded socket is even created). When the network path is dead rather than just slow, DNS/connect fallback behavior apparently adds up to ~180s before the call finally raises, regardless of the 60s `timeout=` argument. Because `im.load()` is called synchronously inside the `async def lifespan()` with no bound of its own, **this blocked the entire app startup** — registry init, Zebu's NIFTY/option-chain resolution, and the ORB-SIM background task's first run all happen *after* this line, so every restart paid the same ~3 min regardless of which broker is primary. This was likely always true since the Dec 1 Angel-One-IP-block incident, just not isolated/measured until now.

**What changed:** `main.py` — both call sites (`lifespan()`'s startup `im.load()`, and the daily pre-market scheduled `im.reload()`) now run through `await asyncio.wait_for(asyncio.get_event_loop().run_in_executor(None, im.load), timeout=10)` instead of a bare synchronous call — caps the wall-clock wait at 10s regardless of where the hang occurs (DNS, connect, or read), then falls through to the existing "continuing with empty/stale instrument data" non-fatal handling. The background thread running the real blocking call isn't forcibly killed if it's still stuck past 10s (Python can't cancel a blocking socket call from outside) — it just keeps running harmlessly until the OS eventually gives up on its own; this only unblocks the *caller*.

**Known caveat:** This doesn't fix Angel One reachability itself — `margincalculator.angelbroking.com` and `apiconnect.angelbroking.com` are still unreachable from this droplet as of this writing, so the instrument master stays on stale/cached data and the Angel-One-path SmartAPI login keeps failing every restart (now within ~7s instead of blocking anything). If Angel One connectivity is ever restored, this fix is a no-op (the executor call just returns quickly instead of timing out).

## 2026-12-22 — Fixed: Zebu NIFTY index resolved to the wrong index (NIFTY NEXT 50, not NIFTY 50)

**Why:** AI Signal Engine (`trade_flow.html`/`ai_signal.html`/`fno_signal.html`) was down on both brokers — confirmed live via `pm2 logs`: `[Zebu] NIFTY index token resolved: 26013 (tsym=NIFTY NEXT 50)`, then `GetOptionChain failed: Invalid Trading Symbol NIFTY` (Zebu's `GetOptionChain` needs the real NIFTY 50 underlying, not "NIFTY NEXT 50"), so `_start_zebu_signal_engine()` throws and falls back to Angel One — which is also unreachable right now (see the two entries above), so the whole engine stayed down.

**Root cause:** `ZebuProvider.nifty_index_token()` in `providers/zebu.py` matched `r.get("instname") in ("UNDIND", "INDEX") or tsym in (...)` — the `instname` half of that `or` is too loose: sibling indices like "NIFTY NEXT 50", "NIFTY BANK", etc. are *also* `UNDIND`/`INDEX` rows in Zebu's `SearchScrip("NSE", "NIFTY")` results, and whichever one comes first in the response wins. The exact-`tsym` list (`"NIFTY 50"`, `"NIFTY-INDEX"`, `"NIFTY INDEX"`, `"NIFTY"`) was already correct and sufficient on its own.

**What changed:** Removed the `instname`-based branch — the match is now exact-`tsym` only.

**Known caveat:** Still unverified live whether Zebu's actual `tsym` for the real NIFTY 50 row is exactly one of the four strings matched (per the original 2026-12-10 entry below, this whole function was a best-guess from Noren-platform convention, not a confirmed live response). If it still can't resolve, the existing `log.warning(f"... could not identify NIFTY index row among candidates: {results}")` fallback will print every candidate row Zebu actually returned — check that log line next if this recurs.

## 2026-12-22 — Zebu quote fetches parallelized (was ~3 min to populate after restart, Angel One was instant)

**Why:** With Zebu now working as primary, the user noticed it took ~3 minutes after a restart for the ORB simulator to show candidates, vs. instant with Angel One. `_orb_capture_sync()` in `main.py` already deduplicates tokens across sessions before quoting (`union_tokens` = union of every session's pool, one `_orb_raw_quotes()` call per cycle) — so the slowdown wasn't redundant calls, it was the quote fetch itself: Angel One's `getMarketData("FULL", ...)` batches up to 50 tokens per HTTP call (`providers/angel_one.py` `_BATCH_SIZE=50`), while Zebu's `GetQuotes` has no batch/multi-token variant — `ZebuProvider.get_market_data()`/`get_ltp()` were doing one sequential HTTP POST per token, so a ~200-240 token universe meant 200-240 sequential round trips.

**What changed:** `providers/zebu.py` — `get_market_data()` and `get_ltp()` now fetch all tokens concurrently via a `ThreadPoolExecutor(max_workers=_QUOTE_WORKERS)` (10 workers) instead of a sequential `for` loop. Per-token logic (symbol lookup, HTTP call, parsing, per-call try/except) is unchanged, just moved into an inner `_fetch()` closure run across the pool.

**Known caveat:** `_QUOTE_WORKERS=10` is a guess, not a measured safe concurrency limit — Zebu/Noren doesn't publish a documented rate limit for `GetQuotes`. If quotes start intermittently failing under load (watch for new `[Zebu] get_market_data {tok}: ...` warnings that weren't there before), lower this constant before assuming it's a token/session problem.

## 2026-12-10 — Broker Gate: switch the primary provider at runtime, no restart

**Why:** `MARKET_DATA_PROVIDER` (the 2026-12-07 env var) only takes effect at process start — switching brokers meant SSH in, edit `.env`, restart. User asked for a UI control to change it "whenever we need."

**What changed:**
- `storage/sqlite_store.py` — new generic `app_settings(key, value, updated_at)` table + `app_setting_get`/`app_setting_set` helpers (reusable for future one-off toggles, not broker-gate-specific).
- `providers/fallback.py` — `FallbackProvider.swap_primary()` flips `_primary`/`_secondary` in place on the live instance.
- `providers/registry.py` — on first `get_provider()` call, the initial primary now comes from the persisted `app_settings` row (`broker_gate_primary`) if one exists, falling back to `MARKET_DATA_PROVIDER` otherwise. New `get_primary_name()` and `set_primary_provider(name)` — the latter calls `swap_primary()` on the live `FallbackProvider` (so the switch is instant, no re-instantiation, no restart) and persists the choice so it survives one too.
- `main.py` — `GET /broker-gate` (current primary/secondary + Zebu configured/token-saved + Angel One session-active flags) and `POST /broker-gate` (`{"primary": "zebu"|"angelone"}`) — the status check reads cached state only (module-level `smart` var, `load_persisted_token()`), it never forces a fresh Angel One login or Zebu refresh just to report status.
- `routes/stockRoute.js` — `GET`/`POST /api/broker-gate`, plain `aiService.proxy()` passthrough.
- `public/mgmt/broker-gate.html` — new admin page (same unlinked-by-design `/mgmt/*` pattern as `stock-inventory.html`): shows active primary→fallback route and broker health, a dropdown + confirm-gated Switch button. Cross-linked with `stock-inventory.html`'s topbar.

**Known caveats:**
- The switch is app-wide and immediate — there's no per-request or per-page override.
- "Angel One session active" only reflects whether something has used that session since the last restart (sessions are created lazily); it being "inactive" doesn't mean Angel One itself is down.
- No authentication beyond the page being unlinked from nav (same as the rest of `/mgmt/*`) — don't link it from anywhere user-facing.

## 2026-12-10 — ORB engine wired into the Zebu/Angel One fallback too

**Why:** The 2026-12-07 Zebu work only covered code already going through `get_provider()` — the ORB engine's own quote fetcher, `_orb_raw_quotes(smart_s, tokens, exchange)`, took a raw Angel One session directly and bypassed the abstraction entirely. Confirmed in production logs: `[ORB-SIM] capture aborted — no SmartAPI session` — every live-path ORB function (`_orb_capture_sync`, `_orb_trigger_poll_sync`, `_orb_outcome_poll_sync`, `_orb_eod_sync`, `/simulator/state`'s open-trade quote refresh, square-off's exit price) aborted outright whenever Angel One was unreachable, regardless of Zebu being configured and working. This was originally deferred because Zebu's `GetQuotes` seemed to lack real dominance data — the 2026-12-10 5-level-depth fix (below) narrowed that gap enough to make it worth doing.

**What changed:**
- `MarketSnapshot` (`providers/base.py`) gained a `vwap` field — needed for ORB's stop-loss-basis calc, previously only available via Angel One's raw `averageTradePrice`. Populated in both `AngelOneProvider` (from `averageTradePrice`) and `ZebuProvider` (from `ap`).
- `ZebuProvider.get_market_data()` — `buy_pct`/`sell_pct` now sum **all 5 depth levels** `GetQuotes` returns (`bq1`..`bq5` / `sq1`..`sq5`), not just top-of-book. Materially closer to Angel One's true dominance than the original level-1-only version (still capped at L5, not the full exchange-wide total — see `zebu.py`'s module docstring).
- `_orb_raw_quotes(tokens, exchange)` (main.py) — dropped the `smart_s` parameter entirely; now calls `get_provider().get_market_data(...)` internally, so it gets the Zebu→Angel One (or Angel One→Zebu, per `MARKET_DATA_PROVIDER`) fallback automatically. All 6 call sites updated to drop the now-unused `smart_s` argument, and the `if not smart_s: return`/`if smart_s else {}` guards that used to abort each caller early were removed (`_orb_capture_sync`, `_orb_trigger_poll_sync`, `_orb_outcome_poll_sync`, `_orb_eod_sync`, `/simulator/state`, square-off).

**Deliberately left Angel-One-only (not fixed):**
- `_orb_capture_sync`'s bench_high/bench_low 1-min candle *correction* (`fetch_candles(smart_s, ...)`) — already degrades gracefully (falls back to the quote-based high/low when it fails), so leaving it as-is was lower risk than porting it.
- `_orb_backtest_sync` (`[ORB-BT]` tag) — full-day 1-min candle backtest feature, not part of the live-scanning complaint this fix targets. Zebu's `TPSeries` has no documented range/rate limit for this kind of bulk historical pull, so it's an open question whether it'd even hold up — left alone for now.
- The single-trade candle-chart endpoint (`fetch_candles(smart_s, ...)` near line 10384) — on-demand chart display, not the continuously-running scanning/trigger/outcome loop. Also: `get_provider().get_candles()`'s documented return columns are lowercase (`open, high, low, close, volume`) while the raw `fetch_candles()` DataFrame this endpoint consumes uses capitalized columns (`High`, `Low`, ...) — porting it would need the consuming code's column references updated too, not just the fetch call.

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
