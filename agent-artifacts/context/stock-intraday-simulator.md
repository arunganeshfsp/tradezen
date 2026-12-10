# Context: stock-intraday-simulator (ORB Simulator)

**Files:**
- `public/stock_intraday_simulator.html` — frontend viewer
- `ai_engine/core/orb_simulator.py` — pure business logic / constants
- `ai_engine/storage/sqlite_store.py` — DB tables + CRUD (orb_candidates, orb_stock_trades)
- `ai_engine/main.py` — background engine + 3 FastAPI endpoints
- `routes/stockRoute.js` — 3 Node proxy routes under `/api/simulator/*`

**Last updated:** 2026-12-10 (ORB engine wired into the Zebu/Angel One fallback)

Extra files added for the matrix feature:
- `public/stock_intraday_matrix.html` — new login-gated page (tabbed 3×3 grid, personal only)

---

## 2026-12-10 — ORB quote fetching no longer Angel-One-only

`_orb_raw_quotes()` (and every function that calls it — capture, trigger poll, outcome poll, EOD fill, live-state refresh, square-off) now goes through `get_provider()` instead of a raw Angel One session, so candidate scanning survives an Angel One outage instead of logging `[ORB-SIM] capture aborted — no SmartAPI session` and doing nothing. Full writeup (including what was deliberately left Angel-One-only — the bench_high/low candle correction, the ORB backtest, and the single-trade chart endpoint) is in `agent-artifacts/context/data-layer.md`'s 2026-12-10 entry, since it's a provider-layer change, not a UI/simulator-specific one.

---

## 2026-11-01 — "Show stocks in this universe" button

User request: a button above "Apply Settings" that shows which stocks the currently-selected universe resolves to.

**What changed:**
- **New backend helper `_orb_resolve_universe(universe: str) -> list[dict]`** (main.py, right after the `_MATRIX_UNI_LABEL` constants) — single-universe version of the pool-resolution rules already duplicated across `_orb_capture_sync` (multi-session) and `_orb_backtest_sync` (single-session). Not a refactor of those two — they're untouched — this is a third, read-only caller of the same rules.
- **New endpoint `GET /simulator/universe-stocks?universe=`** (main.py) — validates against `_ORB_VALID_UNI`, calls the helper, returns `{universe, count, symbols}` (sorted symbol list, no tokens/prices — this is a preview, not a quote fetch, so it's cheap and doesn't need a broker session).
- **`routes/stockRoute.js`** — new `GET /api/simulator/universe-stocks` proxy route (`_simAuth`, same optional-auth pattern as the other simulator routes; this endpoint isn't actually user-scoped but kept consistent with its siblings).
- **Frontend (`stock_intraday_simulator.html` and `stock_intraday.html` — both got the identical change):** a new "👁 Show stocks in this universe" button (`.show-uni-btn`, outline style) placed directly above the existing "Apply Settings" button. Reuses the page's existing `#scanOverlay`/`.scan-modal` CSS (originally built for the Manual Scan popup) for a second overlay, `#uniStocksOverlay`, listing the resolved symbols as small chips (`.uni-chip`). `showUniverseStocks()` reads the **current, unsaved** `#sett-universe` dropdown value (so the user can preview before hitting Apply) and calls the new endpoint; `closeUniverseStocks()` closes it.

**Scope note:** `public/stock_intraday_matrix.html` was deliberately left out of this change — it has no single "Stock universe" dropdown + "Apply Settings" button to anchor to (its universes are a multi-select checkbox row feeding "Enable Matrix"/"Reconfigure" instead). If a similar preview is wanted there, it would need a per-checkbox or per-cell affordance rather than a single button, which is a different UI shape — ask before building it the same way.

**Known caveat:** the preview endpoint resolves the SAME WAY `_orb_resolve_universe` does, which for `inv_` universes means `_load_all_eq_stocks()` (ALL NSE equities), not just F&O — so a Favorites preview can legitimately include non-F&O symbols. This matches the universe's actual scan behavior (see the "Favorites" entry above), it isn't a preview bug.

---

## 2026-11-01 — "Favorites" added as a selectable Stock universe

User request: add a "Favorites" option to the Stock universe selector, sourced from admin.

**What changed:** The simulator's universe already had a generic `inv_<source>` resolution path (added for Strategy Lab — see `_orb_capture_sync` / `_orb_backtest_sync`, which pull symbols via `stock_universe_get(conn, source)` and widen to `_load_all_eq_stocks()` for non-F&O inventory groups). That `source` is the same admin-managed list editable at `public/mgmt/stock-inventory.html` (SQLite `stock_universe` table, `source='favorites'`). This update just opens the existing `inv_favorites` value up to the simulator/matrix endpoints that previously only accepted the four F&O-index universes:
- `_ORB_VALID_UNI` (module constant) now includes `"inv_favorites"` — this is the single validation set used by `/simulator/settings` (full settings save), `/simulator/scan-now` (manual scan override), and `_orb_matrix_session_id` (matrix cell validation). The two inline duplicate sets that used to live inside the settings and scan-now handlers were removed in favor of referencing this one constant, so there's now one place to add a future universe.
- `_MATRIX_UNIS` / `_MATRIX_UNI_LABEL` now include `"inv_favorites"` → `"Favorites (Admin list)"`. The Matrix setup page builds its universe checkboxes from these at runtime (no separate matrix-side change needed), so Favorites now appears as a 4th selectable filter column there, checked by default like the other three.
- `public/stock_intraday_matrix.html`: the grid was hardcoded to `grid-template-columns:64px repeat(3,1fr)` (desktop + the 560px media query). Changed both to `repeat(var(--mx-cols,3),1fr)`, and `renderMatrix()` now does `grid.style.setProperty('--mx-cols', universes.length)` before building the cell HTML — the column count now tracks however many universes the backend returns instead of being frozen at 3.
- `public/stock_intraday_simulator.html` and `public/stock_intraday.html`: added `<option value="inv_favorites">Favorites (Admin list)</option>` to both universe `<select>` elements on each page (the full-settings one and the manual "Scan Now" one).

**Scope note:** no backend pool-resolution code changed — `_orb_capture_sync`/`_orb_backtest_sync` already handled any `inv_` prefixed universe generically before this request (that generic path was built for Strategy Lab's `inv_nifty50`/`inv_favorites`). This was purely an allow-list + UI exposure change so the simulator, live-trading tool, and matrix could reach a path that already worked.

**Known caveat:** Favorites can contain non-F&O equities (it's resolved via `_load_all_eq_stocks`, not the F&O list), so a Favorites-scoped scan/backtest may include stocks the other universe options never would. This matches Strategy Lab's existing `inv_nifty50` behavior — not a new risk introduced here. If the admin's favorites list is empty, the resolved pool is empty and the session simply has no candidates (no error).

---

## 2026-10-14 — Matrix closing time 15:30 → 15:10

User request: the ORB Matrix page should close positions at 03:10 PM, not 03:30 PM.

**What changed:** `POST /simulator/matrix` (main.py, cell-creation handler) default for `f.get("square_off_time", ...)` changed from `"15:30"` to `"15:10"`. This only affects newly-created Matrix cells — existing cells already persisted with `"15:30"` keep that value until the matrix is reconfigured (Disable + Enable, or Reconfigure). The validation range (`09:30`–`15:30`) was left unchanged, so `square_off_time` can still be set up to 15:30 if ever exposed in the UI.

**Scope note:** the shared engine-wide EOD safety net (`core/orb_simulator.py` `is_eod()`/`in_tracking_window()`, and the background loop's "Post-15:30 EOD gate" in `main.py`) still fires at 15:30 — this is a fallback that fills `close_price` on anything still OPEN at day end across ALL ORB-based tools (Matrix, Simulator, Strategy Lab), not the per-cell square-off time. It was intentionally left at 15:30 since Matrix cells now auto-square-off at 15:10, well before that fallback would ever trigger. Strategy Lab's own presets (`_STRATEGIES` dict) hardcode `square_off_time: "15:30"` independently and were not touched (not in scope of this request).

---

## 2026-08-02 — Multi-Timeframe ORB Matrix (parallel scans)

User wanted to monitor 3 scan times (09:16, 10:15, 10:30) across all filters (F&O, Nifty 500, Nifty 50) **at the same time**, on a dedicated page, for their own logged-in account. Answers locked with user: full 3×3 matrix, personal scope, new page with tabs, "stick with existing logic" for breakout levels.

**Core idea — each matrix cell is a synthetic ORB session.** A cell = one `orb_settings` row keyed by a **composite user_id** `{uid}#{HHMM}#{universe}` (e.g. `42#0916#all_fno`), whose `entry_window_start` is the scan time and `universe` is the filter. The capture/trigger/outcome engine already fans out over `orb_list_setting_users()`, so cells are processed automatically. Candidate/trade rows already carry `user_id`, so the same stock appears independently under each cell — **no schema change**. Breakout levels needed **no change**: capture sets `bench_high`/`bench_low` from the running intraday `q.get("high")/q.get("low")` at scan time, so a 10:30 scan naturally uses the 09:15→10:30 range.

**What changed**
- **`main.py` loop (`_orb_simulator_loop`) — per-session timed capture.** Replaced the single global `_auto_scan_done`/`_seen_pre_capture`/`_capture_start` logic. Now tracks `_captured_sessions: set` for the day; each tick, every uncaptured session whose `entry_window_start` has been crossed is collected into `due` and captured in ONE `_orb_capture_sync(..., only_sessions=due)` call (one quote fetch for all). On the first pass per process/day, `_captured_sessions` is seeded from sessions that already have candidates today (mid-day restart safety). This also fixed the old quirk where every personal session captured at the SHARED `""` start time — each session now captures at its own time.
- **`_orb_capture_sync` gained `only_sessions: list | None`** — when provided, `sessions = only_sessions` instead of `[""] + orb_list_setting_users(conn)`.
- **New endpoints** (`main.py`, near settings): `POST /simulator/matrix` (create/replace cells; body `{timeframes, universes, filters}`), `GET /simulator/matrix` (list cells + per-cell badge stats), `DELETE /simulator/matrix` (clear all `{uid}#` rows). All 401 for anonymous. `GET /simulator/state` extended with optional `tf`+`uni` query params → resolves `sess = {uid}#{tf}#{uni}` via `_orb_matrix_session_id()`; all existing state-building reused verbatim.
- **Module constants** `_ORB_VALID_UNI`, `_MATRIX_TIMES=["09:16","10:15","10:30"]`, `_MATRIX_UNIS=["all_fno","nifty500_fno","nifty50"]`, `_MATRIX_UNI_LABEL` added after the sqlite import block.
- **`sqlite_store.py`** — new `orb_delete_settings(conn, user_id)` (mirror of upsert).
- **`routes/stockRoute.js`** — new `GET/POST/DELETE /api/simulator/matrix` (all `_simAuth` + `_simHdr`); `/api/simulator/state` now forwards `tf`+`uni`.
- **`public/stock_intraday_matrix.html`** — new page. Login-gated (redirects to `/learn/auth.html?next=` when no `tz_learn_token`); Bearer-token auth like the simulator. Setup panel (timeframe/universe checkboxes + shared filters) → `POST /matrix`. 3×3 grid of clickable cell pills with live candidate-count + gross-P/L badges (from `GET /matrix`, polled 15s). Selecting a cell polls `GET /state?tf=&uni=` every 7s and renders candidates + simulated trades + phase/summary. Disclaimer line present; SEBI-safe language (Bullish/Bearish setup, "reference levels", no buy/sell directives). Link added from simulator hero.
  - **Flat SL fix (2026-08-03):** setup panel now has a `Flat SL amount ₹` input (`f-sl_amount_rupees`) revealed only when SL basis = AMOUNT (`_toggleSlAmount()`); `enableMatrix()` validates >₹0 and sends `sl_amount_rupees` in filters. Backend already accepted it — the field was just missing from the UI. Each cell stores its own AMOUNT basis + amount; the engine's existing AMOUNT SL path uses it.
  - **EOD export (2026-08-03):** `⬇ Export EOD` button in the matrix card header → `exportEod()` fetches every cell's `GET /state?tf=&uni=` sequentially and builds ONE CSV (`orb_matrix_<date>.csv`) with three blocks — SUMMARY (per-cell counts/win%/gross+net P/L), SIMULATED TRADES, CANDIDATES — every row tagged with scan time + filter. Client-side only (no backend), UTF-8 BOM, SEBI disclaimer footer. Helpers `_csv`/`_downloadCsv`/`_istToday` are local to the page.

**Cell defaults:** `entry_window_end` defaults to `14:30` (so a 10:30 scan can still trigger later in the day); `square_off_time` 15:10 (changed from 15:30 on 2026-10-14 — Matrix cells now auto square-off 20 min earlier; validation range is still 09:30–15:30, so `square_off_time` remains user/matrix-overridable up to 15:30). Shared filters (price band, dom %, min move %, target ₹, slots, cap, SL basis) apply to every cell — only scan time and universe vary.

**Known caveats**
- Efficiency: cell live caches are token-keyed, so 9 cells watching overlapping stocks cost ≈ the same quote volume as watching all-F&O alone (union of tokens). Capture happens at most once per distinct scan time per day.
- Manual square-off is NOT wired for matrix cells — `/simulator/square-off` derives session from the base uid header, not the composite cell id, so it can't target a cell's trades. Matrix trades resolve only via target/SL/auto-square-off. Deliberate (study/compare tool, no live orders).
- The `POST /simulator/matrix` filter validation uses `assert` for bounds; float/int coercion still guards malformed input. Personal tool — acceptable.
- Pre-market, the loop reads settings for all uncaptured sessions every 5s; fine for a few users, could be batched later if user count grows.
- Cells persist as settings rows until `DELETE /simulator/matrix`; they re-capture each trading day at their scan times until removed.

---

## 2026-07-09 (latest) — SL Rule is User-Selectable Again (3 options)

User rule: "Stop loss option should be selected by user. There should be three option. By default, Day low is stop loss for buy order (Day low before the entry) and Day high for sell order. Second option be flat rupees." (Third option kept as VWAP — the previous rule.)

**What changed** (supersedes the "Fixed SL Rule" section below)
- `default_sl_basis` setting is honored again. Canonical values (validated in `_VALID_SL`): `DAY_SMART` (new default), `AMOUNT`, `VWAP`. Old `DAY_HIGH`/`DAY_LOW` values dropped from validation (no page ever sent them).
- New helper `_orb_pick_sl_basis(setting, side, vwap, entry_price)` in main.py maps setting → concrete basis at trigger time:
  - `DAY_SMART` → `DAY_LOW` (BUY) / `DAY_HIGH` (SELL) — day extreme *before entry* (live quote high/low at trigger).
  - `AMOUNT` → flat ₹ study loss: `resolve_stop_loss` AMOUNT path (`pts = sl_amount_rupees / qty`, tick-snapped). Engine now passes `amount=` + `quantity=`.
  - `VWAP` → VWAP when it protects the position, else falls back to day extreme (previous smart rule).
- Applied in `_orb_trigger_poll_sync` (live) and backtest phase 2 (entry-time VWAP/day extremes). Trade rows record the concrete basis used (`DAY_LOW`/`DAY_HIGH`/`VWAP`/`AMOUNT`).
- Candidates now store the session's *setting* value as `sl_basis` (e.g. `DAY_SMART`) instead of the `"SMART"` marker. Old rows with `SMART` still render (legacy label kept in `_slLabel`).
- `sqlite_store.py`: `default_sl_basis` default `VWAP` → `DAY_SMART`.
- Simulator UI: settings static rule description replaced by `#sett-sl` select (3 options, EN/TA hints) + `#sett-slamt` flat-amount input; render/save wired. SL column is side-aware: `DAY_SMART` → "Day Low"/"Day High", `VWAP`/`SMART` → "VWAP / Day Low(High)", `AMOUNT` → "Flat ₹". Tutorial settings step rewritten.
- `algo_stock_trading.html` untouched — its dropdown already sends exactly these 3 values.

**Caveat:** per-candidate SL override (`POST /simulator/sl-basis`, algo page) still updates the candidate row but the engine ignores it — trigger reads the session setting. Saved sessions on the deployed server keep their stored `default_sl_basis` (`VWAP` for anyone who saved before); only fresh sessions get the `DAY_SMART` default.

---

## 2026-07-09 (later) — Fixed SL Rule: VWAP-else-Day-Extreme (SUPERSEDED by section above)

User rule: "Stop loss should be vwap or day low for buy order and day high for sell order."

**What changed**
- SL basis is no longer a user choice. Decided at trigger time:
  BUY → `VWAP` if `vwap < fill_price` else `DAY_LOW`; SELL → `VWAP` if `vwap > fill_price` else `DAY_HIGH`.
  Applied in `_orb_trigger_poll_sync` (live) and backtest phase 2 (using entry-time VWAP/day extremes). Trade rows record the basis actually used.
- Capture and backtest phase 1 store `sl_basis = "SMART"` on candidates (rule marker; resolved later).
- Engine ignores `default_sl_basis` / `sl_amount_rupees` settings entirely (removed from backtest settings reads; AMOUNT/CUSTOM bases unreachable from the simulator engine).
- Simulator UI: per-candidate SL dropdown + custom-SL input REMOVED (static label "VWAP / Day Low" or "VWAP / Day High"); settings "Default SL basis" select + "SL amount ₹" input replaced by a static rule description; related CSS (.sl-sel/.custom-sl-*/.sl-ok) and `onSlChange`/`commitCustomSl`/`_doSetSl` deleted.

**Kept for algo-page compat (not dead code):** `POST /simulator/sl-basis` endpoint, `_OrbSlBasisBody`, `orb_update_candidate_sl`, and the `default_sl_basis`/`sl_amount_rupees` settings fields — algo_stock_trading.html still calls/sends them; the engine simply ignores stored basis at trigger time. Remove when the algo page is aligned.

**Caveat:** day low/high come from the live quote; fallback to bench_low/bench_high (scan ± 1) when the quote lacks them — both always protect the trade given the entry is beyond scan ± 1.

---

## 2026-07-09 — Strict Rules: Scan-Price ±1 Entry + Manual Scan Popup

User defined strict engine rules; several old behaviors violated them and were removed.

**Entry/exit definition (replaces bench candle + day-H/L triggers)**
- Each candidate's scan-time LTP (`ltp_0916`) is persisted; trigger levels locked at scan:
  `bench_high = ltp + 1` (BUY triggers when live LTP > this), `bench_low = ltp − 1` (SELL when LTP < this).
  Example: scanned at ₹1500 → BUY above ₹1501, SELL below ₹1499. Column names are legacy; UI shows "Trigger Above / Trigger Below".
- No more bench-candle fetches in capture — the 0.35s/stock `fetch_candles` loop is gone; scans are quote-only and fast. "Candle unavailable" SKIPPED status no longer exists.
- `resolve_stop_loss()` (core/orb_simulator.py): bench-range validation REMOVED (with a ±1 band it rejected every VWAP stop). Only direction checks remain (BUY: SL < entry; SELL: SL > entry).
- Backtest phase 1 uses the same rule: `bench = ltp_0916 ± 1`; strength ranking heuristic still derived from 09:15 candle range (no historical order-book data).

**Auto scan**
- Fires once when IST clock reaches `entry_window_start` (default 09:20). ALL candidates then WAIT for their trigger — `_orb_auto_trigger_sync` (instant entries at capture price) DELETED, `auto_trigger_count` setting removed everywhere (sqlite defaults, settings body, validation, UI field; `orb_get_settings` pops legacy stored keys).
- Engine loop rewritten: `_auto_scan_done`/`_seen_pre_capture` day-flags replace `_last_capture_time`. Restart mid-day with existing candidates ⇒ auto scan assumed done; restart pre-capture still auto-scans on time.

**Manual scan (Scan Now)**
- Frontend: `scanNow()` opens `#scanOverlay` popup (universe / price range / dominance min % / min move %), prefilled from saved settings. `runManualScan()` POSTs overrides to `/api/simulator/scan-now`. Overrides are session-only — never persisted to settings.
- Backend: `_OrbScanNowBody` (price_min/price_max/dom_min_pct/min_chg_pct/universe); global `_orb_manual_scan_req = {"user", "overrides"}` replaces `_orb_force_rescan` bool. Engine consumes it anytime from 09:15 (works before auto-scan time too; pre-capture gate now also runs trigger/outcome polls when candidates exist).
- Manual scan DELETES existing non-TRIGGERED candidates for that session and inserts the fresh list (TRIGGERED symbols keep trades, are not re-listed). `min_chg_pct` maps onto both buy/sell thresholds.
- Endpoint 400s when: market closed (outside 09:15–15:30 / weekend, unless SIM_FORCE), session already at max_slots, invalid universe/ranges.
- Node route now forwards `req.body`.

**Slot budget** — unchanged mechanism, now rule-verified: trigger poll counts ALL trades today per session vs `max_slots`; trades from auto scan consume budget available for manual-scan candidates (2 used of 5 ⇒ only 3 more can trigger).

**Frontend (stock_intraday_simulator.html)**
- Table headers: Bench High/Low → "Trigger Above" / "Trigger Below" (CSV headers too); auto-trigger settings field removed; tutorial steps rewritten (scan-price ±1 rule, manual-scan-replaces-watchlist); SKIPPED/WINDOW_CLOSED rows render at 0.45 opacity; null trigger levels show "—" not "₹—".
- `algo_stock_trading.html` was intentionally NOT updated this round (user scoped to simulator page) — its auto-trigger settings field is now a silent no-op (backend ignores unknown fields) and its scanNow() still posts `'{}'` (valid: empty overrides). Align it when asked.

**Known caveats**
- `bench_high`/`bench_low` DB columns retained (schema unchanged) but semantics are now "trigger above/below".
- Manual scan request is a single-slot global; concurrent scans from two sessions within the same 5s tick — last one wins (first is dropped silently). Acceptable for current usage.
- A manual scan pre-09:20 followed by the 09:20 auto scan: auto scan UPSERTS on top of the manual watch list (does not delete), so both sets coexist; manual symbols keep their never-WINDOW_CLOSED exemption.

---

## 2026-07-07 — Periodic Rescan + Day H/L Trigger + % Change Filter

**What changed**
- **Trigger condition:** BUY fires when `ltp > session day_high`; SELL when `ltp < session day_low` (live from Angel One `getMarketData("FULL")` → `high`/`low` fields). Falls back to `bench_high`/`bench_low` if unavailable. This replaces the old "cut bench candle H/L" condition.
- **% change filter:** BUY candidates require `change_pct >= buy_min_chg_pct` (default 1%); SELL require `change_pct <= -sell_min_chg_pct` (default 1%). Configurable in Settings. `_orb_chg_cache` (token → chg%) mirrors `_orb_ltp_cache`; surfaced as `change_pct` column in candidates table.
- **Auto-trigger:** `_orb_auto_trigger_sync(today, now_ist)` runs after every capture/rescan. Enters the top N (default 5) strongest BUY and SELL WAITING candidates at their `ltp_0916` capture price. N = `auto_trigger_count` setting. 0 = disabled.
- **Periodic rescan:** `_orb_capture_sync` gains `rescan=False, now_ist=None` params. When `rescan=True`: uses current-1min candle as bench; skips symbols already WAITING/TRIGGERED (per-session). Engine loop tracks `_last_capture_time` and `_last_capture_today`; triggers rescan every `rescan_interval_min` minutes (default 5) while within `entry_window_end`. Day rollover resets `_last_capture_time`. Server restart with existing candidates anchors timer to "now" (no immediate re-capture). `rescan_interval_min = 0` disables periodic rescan (single scan only).
- **New settings:** `buy_min_chg_pct` (0–20, float), `sell_min_chg_pct` (0–20, float), `auto_trigger_count` (0–20, int), `rescan_interval_min` (0–60, int). All in Settings panel with `data-en`/`data-ta` i18n.

- **Scan Now button:** `POST /simulator/scan-now` endpoint sets global `_orb_force_rescan = True`; consumed by the engine loop on its next 5s tick (triggers an immediate rescan + auto-trigger). Returns 400 if the session's trade count >= max_slots. Node proxy at `POST /api/simulator/scan-now`. Frontend: yellow "⟳ SCAN NOW" button in candidates panel header; visible only on live view; disabled (greyed out) when slots full; shows "⟳ SCANNING…" for 8s then forces a state refresh.

**Known caveats**
- Rescan bench candle: at T minutes, bench = T-1 minute candle (rolling ORB, not fixed 09:15). Existing WAITING candidates retain their original bench.
- `ltp_0916` field stores the capture-time LTP for ALL scans (including rescans at 09:30+). The column name is slightly misleading for rescan rows but the value is correct as the entry reference price.
- `_last_capture_time` is a local variable inside `_orb_simulator_loop`; resets on server restart. If candidates exist on restart, the engine anchors to "now" and waits one full `rescan_interval_min` before the next rescan.
- `_orb_force_rescan` is a module-level global; both the endpoint and the engine loop access it from the asyncio event loop (no threading issue). Scan-now is a "fire and signal" — the endpoint returns immediately, the engine picks up the flag within 5s.

---

## 2026-07-06 (later) — Configurable Windows + Amount-Based SL

**What changed**
- **New per-session settings:** `entry_window_end` (default "10:30"), `square_off_time` (default "15:30"), `sl_amount_rupees` (default 900). Time settings are HH:MM strings, validated server-side (entry 09:17–15:00, square-off 09:30–15:30).
- **Engine:** the loop now calls `_orb_trigger_poll_sync` every cycle until 15:30; the poll gates each session by its own `entry_window_end` and marks that session's WAITING candidates WINDOW_CLOSED itself (`_orb_window_close_sync` deleted). `_orb_outcome_poll_sync` auto-squares-off a session's OPEN trades once IST time ≥ its `square_off_time` (exit at live LTP, remark "Auto square-off at HH:MM") — this also fixes the old EOD gap where trades stayed OPEN. `_orb_window_phase(settings)` is session-aware for the UI phase chip. `_orb_parse_hhmm()` helper parses settings times with fallbacks.
- **New SL basis `AMOUNT`:** `resolve_stop_loss()` in core/orb_simulator.py takes optional `amount`/`quantity`; SL = entry ∓ amount/qty snapped to tick. The bench-range validation is skipped for AMOUNT (₹-risk stop isn't tied to the 09:15 candle); direction + positive-price checks still apply. Trigger poll and backtest now compute qty BEFORE resolving SL. Valid in `default_sl_basis` ("AMOUNT") and the per-candidate sl-basis endpoint.
- **Backtest** honors `entry_window_end` (breakout scan range) and `square_off_time` (outcome scan end + exit fallback candle).
- **Frontend:** settings panel has SL amount ₹ input, two `<input type="time">` fields (entry close / auto square-off), and "Fixed ₹ amount" in both the default-SL select and the per-candidate dropdown (`_slOpts`/`_slLabel`).

**Caveats:** capture time (09:16) is intentionally NOT configurable — it anchors to the 09:15 ORB candle. `in_entry_window`/`in_tracking_window` in core/orb_simulator.py still carry the old hardcoded times but are no longer imported by main.py (only used by old tests). All 61 tests in `test_orb_simulator.py` pass with the extended resolver signature.

---

## 2026-07-06 — Per-User Sessions + Fixes

**What changed**
- **Per-user simulator sessions.** `orb_candidates`, `orb_stock_trades`, `orb_settings` all gained a `user_id` column (`''` = shared session). Migration `_migrate_orb_user_scope()` in `sqlite_store.py` rebuilds old tables on first `get_conn()`; existing rows land in the shared session. `orb_candidates` UNIQUE is now `(date, user_id, symbol, side)`; `orb_settings` PK is `(user_id, key)`. All `orb_*` helpers take `user_id` (`None` = all sessions, `''` = shared).
- **Fork model:** a signed-in user stays on the shared session until they first save Settings — that POST copies current shared settings to their user_id and forks them. `_orb_session_id(request)` in main.py resolves the effective session from the `X-User-Id` header. From the next 09:16 capture they get their own candidates/trades (capture + trigger poll iterate `[''] + orb_list_setting_users()`; quotes fetched once for the full universe and filtered per session; 09:15 bench candles fetched once per unique token).
- **Node:** `_simAuth` middleware in stockRoute.js (optional JWT — invalid/absent token falls back to shared) forwards `X-User-Id` on all `/api/simulator/*` routes except trade-verify. Frontend `_hdrs()` sends `Authorization: Bearer tz_learn_token` on every simulator fetch; `#sessBadge` in the status strip shows MY SESSION / SHARED SESSION from `state.session`.
- **Daily trade cap (bug fix):** `max_slots` semantics changed from *max concurrent* to *max trades per day* — resolved trades no longer free a slot. `slots_used` in state = total trades today. Same daily-cap wording used in the backtest.
- **Sticky Square Off column (bug fix):** trades table now has `.trades-tbl` class; last td/th is `position:sticky; right:0` so the button is never clipped on horizontal scroll.
- **Live LTP:** `_orb_ltp_cache` (token → ltp) updated inside `_orb_raw_quotes`; `/simulator/state` merges `live_ltp` into candidates and trades for today only. Shown as columns in both tables (trades: OPEN rows only, direction-aware coloring).
- **CSV export:** both panels have Export CSV buttons (`exportCandidates()` respects the side filter and joins trades by symbol+direction; `exportTrades()` dumps full trade records). Shared `_csvVal`/`_downloadCsv` helpers, UTF-8 BOM, disclaimer footer.
- **Live Watch:** `toggleLiveWatch()` — 5s polling, signal monitor bar with IST clock + phase message, toast on newly-triggered trades. Backtest blocked 09:14–09:18 IST (`_inCaptureWindow()`) so live capture has priority.

**Why** — user reported 6 trades with a 5-slot cap (concurrent semantics surprised them), clipped square-off column, and wanted multi-user tailored settings after realizing two machines share one backend state.

**Known caveats**
- Square-off enforces ownership (403 if trade belongs to another session). trade-verify is unauthenticated (read-only).
- A forked user's session only diverges from the *next* capture; today's shared candidates/trades disappear from their view immediately after forking (their session has no rows for today).
- Backtest is per-session: each user's backtest of the same date stores separate rows.
- Capture cost grows with distinct forked users (candidate persistence + per-session filtering) but quote/candle fetches stay deduplicated.

---

## What This Module Does

Rule-based paper-trading simulator for Opening-Range Breakout/Breakdown (ORB) on Nifty 500 F&O cash stocks. No real broker orders are placed. Runs a background engine in Python that:

1. **09:16** — Captures the ORB anchor candle (09:15 ONE_MINUTE H/L as bench_high/bench_low) for every Nifty 500 F&O stock. Filters by price band ₹700–₹7000, dominant order-book side (≥60%), volume filter. Stores top 25 BUY + 25 SELL candidates in `orb_candidates`.
2. **09:16–10:30 (ENTRY_WINDOW)** — Polls every 5s. When price breaks above bench_high (BUY) or below bench_low (SELL), triggers a paper trade: computes SL from locked basis (VWAP/DAY_HIGH/DAY_LOW/CUSTOM), sizes to ₹900 target with FLOOR qty, stores in `orb_stock_trades`. Max 5 concurrent slots.
3. **10:30 (window close)** — Remaining WAITING candidates → WINDOW_CLOSED.
4. **15:30 (EOD)** — OPEN trades → SQUARE_OFF at stored `close_price`.

---

## Layout (stock_intraday_simulator.html)

```
nav.halo-navbar
hero (htag + h1 + sub)
ctrl-bar (date picker + live status dot)
main-wrap (max-width 1260px)
  status-strip (phase-chip + slots bar 5 pips + sim-banner)
  panel-card: SIMULATED TRADES  ← NOW FIRST
    sim-tbl (11 cols: direction, symbol, fill, invalidation, ref target, qty, investment, R:R, outcome, study P/L, action)
    each trade row is clickable → expands a detail row with:
      Left col: entry time, sim fill, day high/low at entry, VWAP at entry, exit time/price
      Right col: price verification (calls /api/simulator/trade-verify, cached per trade_id)
  panel-card: CANDIDATE STOCKS
    side-tabs: ALL | BULLISH ▲ | BEARISH ▼
    sim-tbl (8 cols: direction, symbol, 09:16 LTP, dominance, bench H/L, SL basis, status)
  summary-strip (total P/L | open investment | win rate | open | target | SL | squared)
disclaimer (SEBI one-liner)
scripts: bootstrap, halo-aurora.js, inline JS
```

---

## Key JavaScript State

| Variable | Purpose |
|---|---|
| `_currentDate` | ISO date string being viewed (IST today or selected past date) |
| `_todayDate` | Today's IST date, computed once on load |
| `_isLive` | `_currentDate === _todayDate`; controls polling, interactive controls |
| `_candFilter` | `'ALL'` \| `'BUY'` \| `'SELL'`; filters candidates table |
| `_stateData` | Last fetched state from `/api/simulator/state` |
| `_settings` | Cached engine settings from `/api/simulator/settings` |
| `_pollTimer` | `setInterval` handle; paused on `visibilitychange` when hidden |
| `_expandedTrades` | `Set<trade_id>` of currently expanded detail rows; preserved across `renderTrades` calls |
| `_verifyCache` | `{trade_id: verifyResult}` cache; populated on first expand, avoids re-fetching |

---

## API (FastAPI → Node Proxy)

| Node path | FastAPI path | Method | Purpose |
|---|---|---|---|
| `GET /api/simulator/state?date=` | `GET /simulator/state?date=` | GET | Returns `{date, candidates, trades, summary, window}` |
| `POST /api/simulator/sl-basis` | `POST /simulator/sl-basis` | POST | Sets SL basis for a WAITING candidate; body: `{date, symbol, side, basis, custom_price?}` |
| `POST /api/simulator/square-off` | `POST /simulator/square-off` | POST | Squares off an OPEN trade at live LTP; body: `{trade_id}` |
| `GET /api/simulator/settings` | `GET /simulator/settings` | GET | Returns all engine settings (with defaults) |
| `POST /api/simulator/settings` | `POST /simulator/settings` | POST | Updates one or more settings; returns full settings object |
| `POST /api/simulator/scan-now` | `POST /simulator/scan-now` | POST | Queues immediate rescan; 400 if session at max_slots |
| `GET /api/simulator/trade-verify?trade_id=` | `GET /simulator/trade-verify?trade_id=` | GET | Fetches ONE_MINUTE candles (cached) for the trade's date, verifies if SL/target was actually hit; returns `{sl_hit_at, tgt_hit_at, verified_outcome, recorded_outcome, day_high_at_entry, …}` |

## Engine Settings

Stored in `orb_settings` SQLite table (key-value). Read by the background engine at each capture/trigger cycle — changes take effect from the **next session's 09:16 capture**.

| Setting | Default | Description |
|---|---|---|
| `target_rupees` | 900 | Study P/L target ₹ per trade |
| `max_slots` | 5 | Max concurrent open simulated trades |
| `universe` | all_fno | Stock universe: `all_fno` / `nifty500_fno` / `nifty100_fno` / `nifty50` |
| `default_sl_basis` | VWAP | SL basis applied to candidates at capture; per-stock override still possible |
| `price_min` | 700 | Min price filter (₹) |
| `price_max` | 7000 | Max price filter (₹) |
| `dom_min_pct` | 50 | Min order-book dominance % to qualify as candidate (50 = any majority, matches F&O Scanner) |
| `candidate_cap` | 10 | Watch list size per side (10 BUY + 10 SELL, strongest dominance first) — changed from 25 on 2026-07-09 |
| `entry_window_start` | 09:20 | Auto-scan time (HH:MM); also drives status messages |
| `buy_min_chg_pct` | 1.0 | Min abs % move from prev close (single threshold for both sides since 2026-07-08) |
| `sell_min_chg_pct` | 1.0 | Legacy mirror of the above; kept for API compat |

Helper functions in `storage/sqlite_store.py`: `orb_get_settings(conn)` (returns typed dict with defaults), `orb_upsert_settings(conn, updates)`.

Universe symbol sets defined as frozen sets in `main.py`: `_NIFTY50_SYMS` (~50), `_NIFTY100_SYMS` (~100). Applied by filtering the Nifty500 F&O stocks at capture time.

---

## SEBI Display Mapping (applied at render sites only)

| Internal value | Display label |
|---|---|
| `BUY` | `BULLISH ▲ (SIM)` |
| `SELL` | `BEARISH ▼ (SIM)` |
| `trigger_price` | Sim. Fill |
| `stop_loss_price` | Invalidation |
| `target_price` | Ref. Target |
| `SL_HIT` | INVALIDATION HIT |
| `TARGET_HIT` | REF. LEVEL REACHED |
| `pnl` | Study P/L |
| `SQUARE_OFF` | SQUARED OFF |

---

## Background Engine Constants (core/orb_simulator.py)

```python
SIM_TARGET_RUPEES = 900     # target rupees per trade
SIM_CAPITAL = 100_000       # nominal capital for sizing
SIM_TICK = 0.05             # price tick rounding
SIM_MAX_SLOTS = 5           # concurrent open trades
SIM_CANDIDATE_CAP = 25      # max candidates per side
SIM_PRICE_MIN = 700         # filter: min price
SIM_PRICE_MAX = 7000        # filter: max price
SIM_DOM_MIN_PCT = 60        # filter: min dominant-side order-book %
```

---

## Known Caveats

- **Time handling:** All time comparisons use naive IST (`datetime.utcnow() + timedelta(hours=5, minutes=30)`). The `_IST` timezone in `core/orb_simulator.py` exists but the background loop uses naive datetimes for consistency with the rest of codebase.
- **`SIM_FORCE_WINDOW=1`** env var bypasses all time/weekday gates for testing. Set before starting the server.
- **VWAP at trigger:** Uses `getMarketData("FULL")` → `averageTradePrice`. Not available from `MarketSnapshot`; raw API call is made in `_orb_raw_quotes`.
- **Token lookup in outcome poll:** `orb_stock_trades` table has no `token` column. Outcome poll builds a `sym_to_token` dict by joining with `orb_candidates` at start of each poll tick.
- **One trade per stock per day:** A symbol that has already resolved (TARGET_HIT, SL_HIT, SQUARE_OFF) frees its slot, but a new trade for the same symbol is not started again.
- **Past-date view:** The date picker defaults to today (IST). Selecting a past date renders history in read-only mode (polling stops, SL dropdowns disabled, square-off buttons hidden).
- **Rate limits:** 50-token batches for `getMarketData` with 150ms between batches; ~0.35s sleep between `getCandleData` calls.
- **`cup_handle.md`** — separate module, unrelated to this simulator despite "breakout" overlap.

---

## Open Issues

- EOD square-off uses the stored `close_price` field (set at 15:30 poll). If server restarts between 15:20–15:30, some OPEN trades may miss the close price; `square-off` endpoint falls back to live LTP fetch which would fail post-market.
- No SMS/push notification when a trade triggers. Future: integrate with a notification hook.
- Historical capture: only today's session is run by the engine. Past date data is only queryable if the server was running on that date.
