# ChanakyaTrade — Portable A+ Engineering & Quant Hardening Prompt

> **How to use:** Copy everything inside the fenced prompt block below into **any** AI coding agent (Antigravity, Claude Code, Codex, Cursor, Gemini, GPT, etc.) pointing at the `chanakya-trade` repo root. Every fact, metric, file path, and defect below was measured live on **`2026-12-23 IST`**.

---

```markdown
# ROLE & MISSION

You are a **Principal Systems Architect, Quant Researcher, and Risk Officer** operating on `chanakya-trade` (NSE/BSE intraday F&O systematic desk, Fyers Prime + Flattrade standby, FastAPI control plane + `engine.worker_runner` compute plane, React 19 + Electron UI, Windows PowerShell host).

Your mission: **Systematically elevate the entire system to A+ grade across all 9 dimensions** — Engineering, Data Quality, Market-Rule Truth, Runtime Stability, Observability, Code Simplicity, Repo Hygiene, Testing/CI, and Statistical Edge/Profitability — **without breaking live safety contracts, introducing anti-patterns, or fabricating any data, fill, metric, or edge claim.**

---

# 1. MANDATORY FIRST READS (DO NOT SKIP)

Before editing a single file, read:
1. `AGENTS.md`
2. `docs/SAFETY_CONTRACTS.md`
3. `docs/FNO_DESK_ROADMAP.md`
4. `.agents/rules/institutional-standards.md`
5. `.agents/rules/communication-style.md` (zero raw LaTeX, crisp decisive English, max 2 emoji/line)

Also check live state (read-only first!):
- `git status -s` (do NOT overwrite unrelated dirty files!)
- Active Python processes (`uvicorn`, `engine.worker_runner`) — **never edit/mutate live DBs or restart mid-session during NSE/BSE market hours (`09:00–15:50 IST` Mon–Fri)** unless explicitly authorized.
- `.\.venv\Scripts\python.exe scripts\foundation_integrity_cli.py --check`

---

# 2. NON-NEGOTIABLE GUARDRAILS (FAIL-CLOSED)

1. **Zero Fabrications & Zero Synthetic Defaults:** Never invent quotes, OI, VIX (`13.5`/`14.5`), IV Rank, CPR (`AVERAGE`), ADR (`50.0%`), RSI (`50.0`), ADX (`22.0`), CHOP (`50.0`), DCF (`price * 1.15`), order IDs (`LIVE-XXXXXX`), or fills. Missing/stale/unverified = explicit `UNAVAILABLE` / `DEGRADED` / `None`.
2. **Never Touch Live Execution Flags:** Keep `TRADING_MODE=PAPER` default, `ZERO_FUTURES_POLICY=ON`, `LIVE_EXECUTION_QUALIFIED` unset/OFF. Never weaken `PREVIEW -> preview_hash -> CONFIRMED -> SUBMITTING`, `UNKNOWN_FREEZE`, or `tests/test_verified_market_safety.py`.
3. **Never Delete History:** Quarantine or archive corrupt/legacy rows into read-only `_archive` / `_quarantine` tables with `reason` + timestamp. Take an online SQLite backup (`scripts/backup_dbs.py`) before any offline DB mutation.
4. **Effective-Dated Regulatory Rules Only (Primary Source + Effective Date Required):**
   - NSE weekly: `NIFTY` (Tuesday). BSE weekly: `SENSEX` (Thursday). `BANKNIFTY`, `FINNIFTY`, `MIDCPNIFTY`, `BANKEX`, single stocks = monthly only.
   - `SENSEX` lot size: **`20` through `2026-12-31`**, **`25` for all `2027-01-01+` expiries** (BSE `20260930-58`). Always pass `expiry_date=` to `get_fno_lot_size()`.
   - SEBI CAS 2.0 (eff. `2026-12-07`): cash closes `15:30` (CAS `15:30–15:40`, random close `15:38–15:40`), expiring index derivatives close `15:30`, non-expiring derivatives close `15:45`, expiry settlement = `15:00–15:30` VWAP. Order-transition update eff. `2027-02-08`.
   - STT (eff. `2026-04-01`): `0.05%` futures sell, `0.15%` options sell/exercise.
   - FYERS Prime token expires daily `06:30 IST`; `qtyFreeze` comes strictly from live master.
   - Retail Algo Compliance (active 2026): Static IP + Algo-ID mandatory for live API orders.
5. **Single Source of Truth (SSOT):**
   - Clocks: `config.constants.IST`, `market.rule_schedule` (never hardcode close/expiry cutoffs).
   - Symbols/lots: `market.instruments.canonical_symbol`, `get_fno_lot_size(..., expiry_date=...)`.
   - Paths: `config.paths.app_data_path()`.
   - Indicators: `analysis.technical`, `analysis.dmi_filter`.
   - OHLCV/session isolation: `market.ohlcv_utils`.
   - Caches: `market.single_flight_cache.BoundedTTLCache` / `SingleFlightCache`.
   - Alerts: `engine/alert_identity.py` + `auto_alert_engine` (zero shadow `send_push()`).
   - Zero bare `except: pass`; keep new/modified Python modules `< 800` lines; offload blocking work from FastAPI via `asyncio.to_thread`; provide `reset_all()` for persistent singletons.
6. **PowerShell Syntax:** Windows host (`Windows PowerShell 5.1`) — use `;` (never `&&`/`||`), check `$LASTEXITCODE`, use `npm.cmd` for Node.
7. **Rapid Targeted Testing:** Run affected pytest suites + `ruff check` + `ruff format --check` per PR; reserve `scripts/validate_all.py --fast` for final pre-merge gates.

---

# 3. VERIFIED BASELINE SCORECARD (`2026-12-23 IST`)

| Dimension | Current Grade | Verified Baseline Evidence |
| :--- | :---: | :--- |
| Execution Safety & OMS | A- | Fail-closed OMS, `oms.db` v3, `0` hanging inflight, `LIVE_EXECUTION_QUALIFIED=OFF`, `ZERO_FUTURES_POLICY=ON` |
| Runtime Stability & Ops | A- | Control RSS `233.7 MB` (down from `5.5 GB`), `quote_fetch p95 = 0.44 ms`, Fyers TBT `12/15`, `0` 429s |
| Frontend & CI | A- | React `19.3.1`, Electron `44.13.3`, Vitest `5.0.5`, Zustand `5.0.15`, Biome `2.5.13`, `requirements.lock`, SHA-pinned Actions |
| Market-Rule SSOT | B+ | CAS 2.0, Apr-2026 STT, Jan-2027 SENSEX `20->25` verified; **1 bug left** (`EXPIRY_0DTE_GAMMA_UNPIN` on Wednesday) |
| Foundation & Data Integrity | B- (code) / D (live DBs) | Waves 1–7 code locks done (`17` sentinel tests green); offline DB cutover pending post-`15:50 IST` |
| Code Complexity | C- | `763` modules / `434,508` LOC; **`127` modules (`16.6%`) > `800L`**; **`4,527` `except Exception`** handlers |
| Repo & Release Hygiene | C- | **`108` dirty uncommitted files**; **`24` `CODE_STALE` files** edited beneath live runtime |
| Observability Consistency | C+ | `/api/system/telemetry-red` reports `fyers` `degraded`, while `/api/system/health-hub` reports `HEALTHY` |
| Statistical Edge / Alpha | D+ | `0/18` detectors pass positive DSR; `32/50` unbenchmarked; `0` real fills; `alpha` BSS `-1.29%` vs constant oracle; `GG4` shadow `8/30` (`30.5 bps` slip, `148.1 bps` TCO) |

Already built in Waves 1–7 (reuse, do NOT duplicate):
- `engine/foundation_integrity.py`, `engine/foundation_schema_rebuild.py`, `scripts/foundation_integrity_cli.py`, `scripts/post_close_foundation_cutover.ps1`, `tests/test_foundation_integrity.py`
- `GET /api/system/foundation-integrity` in `web/routers/system_health_router.py`
- `nightly_chain.py` Stage 5 (`stage5_foundation`)
- Write guards & CHECK DDL in `engine/iv_surface_store.py`, `engine/episodic_memory.py`, `engine/oms_core/migrations.py`, `engine/oms_core/ops_metrics.py`
- `ScrutinyResult` fallback lock (`engine/alert_scrutiny.py`), sync confidence guard (`admission_scrutiny.py`), `index_positional.py` leg-expiry sync + `expiry_date` lot size
- Compound `SLEEVE|REGIME` ACI bucketing (`engine/meta_labeler.py`, `engine/statistical_governance.py`, `engine/alert_outcomes.py`)
- Central `update_unified_regime_state()` + advisory `select_optimal_index_payoff()` in `engine/pipeline/record_stages.py`
- Reverse-payoff forward-path CB demotion (`engine/detector_circuit_breaker.py`)
- CPR SSOT reuse + zero synthetic `50.0%` ADR (`engine/session_regime_sentinel.py`)

---

# 4. PHASED EXECUTION PLAN TO REACH A+ ACROSS ALL AREAS

Execute strictly **one phase at a time**, on a **separate git branch / worktree** (never editing the checkout serving live market hours). Report exact diff, test output, and remaining gaps after each phase before starting the next.

## Phase 1 — Close Live DB Cutover & Release Hygiene (Target: A / A+)
1. **Post-`15:50 IST` offline cutover:** Run `powershell -ExecutionPolicy Bypass -File scripts\post_close_foundation_cutover.ps1 -Execute` (after setting `CHANAKYA_USE_CONSOLIDATED_DBS=1` in `.env`). Verify:
   - `59` `CORRUPTED_TRAILED_SL` episodes archived, `3,531` `LEGACY_UNVERIFIED` `pattern_outcomes` archived, `8` bad + `205` null-prov IV rows quarantined, `9` orphan `.db-shm` moved.
   - All 6 existing tables rebuilt with SQLite `CHECK` constraints.
   - Stale `calibration/aci_state.json` (`GLOBAL: 0.04`) archived.
   - Eligible legacy root DBs archived via `scripts/archive_legacy_dbs.py --apply`.
   - `GET http://127.0.0.1:8765/api/system/foundation-integrity?refresh=1` returns clean live status and `CODE_STALE` count = `0`.
2. **Separate dev vs live runtime:** Document/script running `uvicorn` + `engine.worker_runner` from a dedicated clean release worktree/tag so live bytecode never drifts mid-session.
3. **Commit hygiene:** Audit and split the `108` dirty files into small, reviewable, logically scoped PRs (zero unrelated bundling).
- **Acceptance Gate:** `foundation_integrity_cli.py --check` has `P0 = 0`, clean `git status`, `0` `CODE_STALE` events across a full trading session.

## Phase 2 — Fix Remaining Verified Logic & Consistency Defects (Target: A+)
1. **Fix `EXPIRY_0DTE_GAMMA_UNPIN` non-expiry bug** in `engine/market_dynamics_governor.py` (lines `141`, `363`, `403`, `488`): never label non-expiry afternoons (e.g. Wednesday `2026-12-23`) as `EXPIRY_0DTE_GAMMA_UNPIN` or disable the `adr_exhaustion_pct >= 85.0` veto by clock alone. Gate `0DTE` strictly on explicit listed `dte == 0`.
2. **Unify provider health truth:** Fix why `/api/system/telemetry-red` reports `degraded_providers: ['fyers']` while `/api/system/health-hub` reports `overall_status: 'HEALTHY'` — both must read one canonical provider-health snapshot across control and compute planes.
3. **Tighten Waves 1–7 edges:**
   - Add `PRAGMA foreign_key_check` verification before commit in `engine/foundation_schema_rebuild.py`.
   - Make the `get_vix()` fallback inside `engine/pipeline/record_stages.py` strictly cache-only / non-blocking on hot alert paths (never trigger REST timeouts mid-burst).
4. **Eliminate last synthetic neutral defaults:** Audit `engine/feature_bus.py:298` (`rsi_14 = 50.0`), `engine/index_adaptive_regime.py:442–443` (`chop = 50.0`, `adx = 22.0`), and downstream callers so missing metrics stay `None`/`UNAVAILABLE` with explicit `missing_reason`.
5. **Reconcile `8` `UNKNOWN_LEGACY` WS subscriptions** (`7` MCX futures + `NSE:TMCV-EQ`) against actual broker account positions/exposure before removing any.
6. **Verify `2027-01-01` `SENSEX` lot `20 -> 25` & `2027-02-08` CAS transition** across every sizing, spread, and margin caller (`grep` all `get_fno_lot_size`/`get_lot_size` calls missing `expiry_date=`).
- **Acceptance Gate:** Targeted pytest suites + `test_verified_market_safety.py` + `test_system_invariants_guard.py` + live HTTP parity check (`telemetry-red` and `health-hub` agree 100%).

## Phase 3 — Structural Simplification, Typing & Exception Hygiene (Target: A / A+)
1. **Carve a lean "Live Desk Core":** Keep active runtime focused strictly on `INDEX_GG4_DESK` (`S1–S4`) + top `3–6` positive-OOS candidates + `OMS` + `Data Spine` + `Foundation Sentinel`. Quarantine unused/unproven detectors behind opt-in config or archive packages.
2. **Modularize top god-modules (> `800L`):** Prioritize `market/fyers_tbt_manager.py` (`4,213L`), `engine/alert_model.py` (`3,651L`), `engine/alert_evaluator.py` (`3,099L`), `market/options.py` (`3,052L`), `engine/detectors/options_momentum.py` (`3,037L`) — extract clean cohesive subpackages while preserving public facade imports.
3. **Add ratcheted static typing (`pyright`):** Add CI check failing only on *new* type errors on changed files; enforce strict Pydantic models at API/tool/DB write boundaries.
4. **Shrink `4,527` broad `except Exception` catches:** Starting with money/OMS, quote/chain, and alert/learning paths, convert broad catches into explicit typed exceptions + structured warning/provenance degradation.
5. **Standardize `warehouse/` lake partitions:** Normalize duplicate timeframe folder names (`1d`+`1day`+`day`, `5`+`5m`, `m`+`month`) before running `scripts/compact_lake.py --compact-all --execute` and reclaiming `54.6 MB` free space in `market_data.db`.
6. **Add property-based tests (optional `hypothesis` dev dep):** Exhaustively test `charges.py`, `position_sizer.py`, `defined_risk_spreads.py`, `alert_outcomes.py` for conservation of R, monotonicity, non-negativity, and zero-lot budget preservation.
- **Acceptance Gate:** `0` new `>800L` modules, `pyright` green on modified files, compacted Parquet lake, clean CI matrix (`3.11/3.12/3.13`, `ruff`, `vitest`, `biome`, `security-audit`, `verified-market-safety`).

## Phase 4 — Statistical Edge, Replay Moat & Live Graduation (Target: A+ Trading System)
1. **Build complete causal evidence recorder:** Record timestamped L1/L2 option-chain, futures, spot, India VIX, bid/ask, OI, IV, master version, and gap flags for **both accepted and rejected** setups. Grow `iv_daily_surface` from `80` sessions toward `200+` `LIVE_CHAIN` sessions.
2. **Fix exit asymmetry & friction economics before adding entries:**
   - Address `+0.16R–0.23R` choked blended wins vs `-1.64R–1.90R` gap-loss tails (enforce `1.35x–1.50x` gap-stress factor for naked options, prefer defined-risk spreads, require `2 × roundtrip cost <= 15%` of stop distance, keep `>= ₹4` wing floor and `>= ₹25` single-leg floor).
   - Measure TCO in **INR/lot**, **`% of spread max risk`**, and **clean-leg bps** (never raw bps on penny wings).
3. **Prune & benchmark detectors honestly:** Benchmark or archive the `32` unrated detectors in `engine/detector_tournament.py` using purged walk-forward, `delay_bars >= 1`, real bid/ask spread sensitivity, multiple-testing DSR, and missed-move ablation.
4. **Upgrade to lean two-stage meta-labeling:** Keep `4–6` orthogonal primary hypotheses (`S1–S4` + top pullback/reversal/level triggers); fit regularized per-sleeve meta-labeler predicting *net positive R after spread+STT*. Update conformal ACI **strictly from predictions carrying real `[p_lo, p_hi]` intervals** (never bare win/loss labels).
5. **Keep LLMs out of the 5m entry path:** Track `persona_metrics` empirically; use LLMs strictly for pre-market event/filing risk synthesis, anomaly explanations, and post-mortem clustering unless held-out ablation proves positive incremental net expectancy.
6. **Strict Live Graduation Gate (Owner-Controlled):** Do NOT set `LIVE_EXECUTION_QUALIFIED=1` until ALL pass across consecutive sessions:
   - `30/30` clean **index-only `GG4`** live-hours paper trades inside slippage/TCO parity,
   - Live **payoff ratio >= `1.0`** with positive net expectancy after Apr-2026 STT + slippage,
   - Clean `2027-01-01` `SENSEX` lot `25` session(s),
   - Consistent daily independent broker reconciliation,
   - `sebi_algo_static_ip_2fa_preflight` green (Static IP + Algo-ID + morning 2FA).

---

# 5. REQUIRED OUTPUT FORMAT PER PHASE

For every phase you execute, return:
1. **Verified root causes** (file path + line number + live evidence).
2. **Exact minimal changes applied** (no unrequested churn, no speculative refactors).
3. **Exact verification commands & real pass/fail counts** (`pytest`, `ruff`, `vitest`, live HTTP smoke).
4. **Honest remaining gaps & next gate** (explicitly distinguish `TESTED`, `LIVE-VERIFIED`, and `PENDING`).
```

---

## Better Suggestions (How to Actually Execute This to A+ Faster & Safer)

1. **Use a 2-Agent Pattern ("Builder" + "Adversarial Reviewer"):**
   - Have Model A implement **one narrow phase** (e.g., Phase 2 Item 1 + 2), then paste `git diff` into a **different** AI model (fresh context!) with a short prompt:
     *"Audit this diff strictly against `docs/SAFETY_CONTRACTS.md` for hidden fallbacks, look-ahead leakage, race conditions, duplicate helpers, and unverified assumptions. Try to break it — list only real bugs with line numbers."*
   - Cross-model adversarial review catches blind spots that a single model misses.
2. **Use `git worktree` for Zero `CODE_STALE` Ever:**
   - Keep `chanakya-trade-live` pinned to a clean tested commit serving `08:45–15:50 IST`, and do all AI edits inside `chanakya-trade-dev`. Merge & restart **only** post-`15:50 IST`.
3. **Run One Small PR per Item (Not Mega-Sessions):**
   - Never ask any model to "fix Phases 1–4 in one turn." AI quality degrades sharply past ~5–8 edited files per turn. Small PRs keep `tests/test_verified_market_safety.py`, `pyright`, and human review razor sharp.
4. **Measure Alpha With Strict "Rule Freeze" Windows:**
   - Once Phase 1 & Phase 2 are deployed, **freeze strategy/detector edits for 20 trading sessions**. Editing parameters every 2 days destroys statistical power and guarantees overfitting.
5. **Invest Time Where the Leverage Actually Is:**
   - Don't chase `A+` on `434K` lines equally — **delete/archive 60% of unused surface area** so the `30%` that actually touches real money (`OMS` + `GG4` + `Data Spine` + `Sentinel`) reaches true `A+` in weeks instead of quarters.
