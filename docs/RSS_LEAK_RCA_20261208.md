# RSS Memory Leak Root Cause Analysis & Remediation (`2026-12-08`)

> **Incident:** During the Tuesday Dec 8, 2026 Nifty `0DTE` `PAPER` session (`docs/EXPIRY_DAY1_PAPER_AUDIT.md`), `uvicorn web.api:app` RSS grew to `5,491.54 MB` within `43` minutes (`uptime=2,577s`).  
> **Target:** Steady-state backend RSS `< 1,800 MB` in `INDEX_GG4_DESK` focus mode, `< 5s` `AutoAlertEngine` scan cycles, `< 3s` `options_chain` p99.

---

## 1. Root Causes Isolated (`tracemalloc` + Code Audit)

1. **`_UNDERLYING_BUCKET_CACHE` Pinning Evicted 87 MB Symbol Master Dicts (`market/contract_selection.py`):**
   - `get_listed_contracts()` called `load_master("NSE_FO")` and `load_master("BSE_FO")`, decoding `86,510` + `9,211` contracts (`~272 MiB` / `3.21M` Python dict allocations in `json/decoder.py:361`, `+680.6 MB` RSS in `32.44s`).
   - `_UNDERLYING_BUCKET_CACHE` (keyed by `id(records)` up to 9 copies) cached `(key, row)` references to every dict entry without any `register_trim_callback`. Even when `trim_symbol_master_cache()` popped `NSE_FO` / `BSE_FO` from `_IN_MEMORY_CACHE`, `_UNDERLYING_BUCKET_CACHE` retained the full `272+ MiB` JSON trees (`1,252.2 MB` RSS unchanged post-force-trim), and each reload created a new `id(records)` pinning additional `~272 MiB` generations.
2. **Incomplete `trim_symbol_master_cache()` & SQLite Cold-Bypass (`market/symbol_master.py`, `market/instrument_master.py`):**
   - `trim_symbol_master_cache()` never popped `_UNDERLYING_ROWS_INDEX` and gated `("NSE_FO", "NSE_CM")` eviction behind `if evicted == 0:`, skipping `NSE_FO` eviction whenever a cold master (e.g., `BSE_FO` on Sensex days) was present.
   - `get_listed_contracts()`, `resolve_active_future()`, `get_active_expiries()`, and `get_quantity_freeze_info()` bypassed SQLite `instrument_master.db` (`master_contracts`) and loaded full JSON files from disk; `get_symbol_info()` also fell through to full JSON parsing for expired contracts (e.g., `NIFTY2026100822600PE` on startup) when SQLite already proved absence.
   - `upsert_master_contracts()` ran `DELETE` + `executemany()` under `SQLiteConnectionPool.acquire()` (`isolation_level=None` autocommit) rather than `.transaction()`.
3. **Unreachable `trim_memory_if_needed()` Threshold on 32+ GB Hosts (`engine/memory_guard.py`, `config/runtime_profile.py`):**
   - On `32+ GB` hosts, `RuntimeProfile.process_rss_warn_mb` resolves to `8,192 MB` (`MODERATE = 6,144 MB`), so `web/api.py`'s 60-second `trim_memory_if_needed(False)` loop remained idle at `5,491 MB` RSS (`NORMAL`).
4. **Excess Per-Thread SQLite Cache & Non-Index Chain Scope (`engine/eod_store.py`, `market/oc_manager.py`, `config/discovery_policy.py`):**
   - `eod_store.py` allocated `page_cache_kb=64000` (`64 MB`) per thread-local connection across worker pools and `600` L1 DataFrames.
   - `FNO_ONLY` scanned `214` equity F&O underlyings and 6 default index chains instead of scoping live `GG4` desk focus to `NIFTY`, `BANKNIFTY`, and `SENSEX`.

---

## 2. In-Place Fixes Applied

- **`market/instrument_master.py`:** Added atomic `_get_pool().transaction()` in `upsert_master_contracts()`, migrated `trade_status` and `qty_freeze` columns onto `master_contracts`, and added `get_master_records_for_underlying()` + `has_fresh_master()` for sub-millisecond single-underlying and authoritative-absence SQLite lookups.
- **`market/contract_selection.py`:** Added `clear_contract_selection_cache()` registered with `register_trim_callback`, lowered `_UNDERLYING_BUCKET_CACHE` cap to `3`, skipped caching subsets `< 10,000` rows, and routed `get_listed_contracts()` via SQLite `get_master_records_for_underlying()` first when fresh.
- **`market/symbol_master.py`:** Routed `get_symbol_info()` (absent shortcut), `get_quantity_freeze_info()`, `resolve_active_future()`, and `get_active_expiries()` via fresh SQLite `master_contracts` first; updated `_schedule_sqlite_master_index()` to auto-evict large primary masters after SQLite indexing in `INDEX_GG4_DESK` / `> 900 MB`; updated `trim_symbol_master_cache()` to clear all `_IN_MEMORY_CACHE`, `_UNDERLYING_ROWS_INDEX`, `_UNDERLYING_STRIKES_INDEX`, and `_UNDERLYING_BUCKET_CACHE` entries unconditionally.
- **`engine/memory_guard.py`:** Added soft hygiene RSS ceiling (`1,350 MB` in `INDEX_GG4_DESK`, `2,000 MB` otherwise) and `180s` periodic idle hygiene trimming (`>= 750 MB` RSS) in `trim_memory_if_needed(force=False)`, preserving `RuntimeProfile` classification semantics and executing registered trim callbacks + `gc.collect()` + `pyarrow.default_memory_pool().release_unused()`.
- **`engine/eod_store.py` & `market/oc_manager.py` & `config/discovery_policy.py`:** Lowered `page_cache_kb` to `8000` (`8 MB` per thread) and `_L1_MAX_ITEMS` default to `256`; introduced `INDEX_GG4_DESK` focus profile scoping scanners, WS grids, and `OptionsChainManager` to `NIFTY`, `BANKNIFTY`, `SENSEX` (+ `INDIAVIX` and existing exposures), bypassing Flattrade fallback when `is_fyers_prime_healthy()` is `True`.

---

## 3. Measured Before / After Verification

| Check (`tracemalloc` & Runtime Bench) | Before Fix | After Fix | Delta |
| :--- | :--- | :--- | :--- |
| `get_listed_contracts("NIFTY", "BANKNIFTY", "SENSEX")` Latency | `32.44s` | `0.110s–0.186s` | `~174x` faster |
| `get_listed_contracts` Incremental RSS + In-RAM Masters | `+680.6 MB` (`926.5 MB`, `['NSE_CM','NSE_FO','BSE_FO']`) | `+7.4–8.0 MB` (`253.4 MB`, `0` F&O JSONs) | `-673 MB` |
| Full `auto_alert_engine` + `web.api` + Contracts Boot RSS | `788.9 MB` (post-lookup `1,252.2 MB`) | `497.5 MB` (post-lookup `503.5 MB`) | `-291 MB` boot |
| Post `trim_memory_if_needed(force=True)` RSS | `1,183.9–1,252.2 MB` (retained by bucket cache) | `229.2–376.5 MB` | `-70%` |
