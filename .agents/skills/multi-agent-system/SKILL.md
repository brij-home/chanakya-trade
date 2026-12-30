---
name: multi-agent-system
description: >-
  Orchestrate, tune, and extend the multi-agent AI pipeline in chanakya-trade,
  including Smart Funnel (Stage 1-4), Bull vs Bear debates, persona agents,
  DAG orchestrator, tool definitions, and Dual-LLM routing.
---

# Multi-Agent System & Smart Funnel Runbook

## Core Architecture

The AI layer uses a multi-tier pipeline designed to maximize accuracy and minimize token consumption:

### Stage 1 — 0-Token Quant Pre-Filter
[`agent/smart_funnel.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/smart_funnel.py)

Runs deterministic, pure-Python checks on technical indicators (RSI, EMAs, Supertrend, 200-DMA), valuation (PE/PB, ROE, D/E), Sector RRG momentum tailwinds, and Forensic accounting/governance red flags. Discards unqualified stocks with explicit rejection reasons before invoking any LLMs.

### Stage 2 — Shared Macro Context
Injects India VIX, NIFTY 50 breadth, FII/DII institutional flows, USD/INR, Crude oil, Gold, and Sector RRG rotation matrix into a shared context object.

### Stage 3 — Adversarial Multi-Agent Debate & Dual Council Architecture
[`engine/council/`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/council), [`agent/multi_agent.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/multi_agent.py), [`agent/personas.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/personas.py), [`agent/persona_agent.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/persona_agent.py)

- **Primary Live Default — 6-Seat F&O Desk Council** (`fno_desk`, via `engine.council.aggregator.run_fno_council`):
  1. `structure_timing` (Structure, VWAP, CPR, ADR, RVOL)
  2. `volatility_payoff` (IV/VRP, skew, spreads vs naked, Apr-2026 STT, Jan-2027 SENSEX `20->25` lot transition)
  3. `microstructure_execution` (NFO TBT-50 vs BFO L2-5, causal VPIN >= 0.70, FutEq MWPL 60/80/95%, physical expiry week, CAS)
  4. `macro_event` (FII/DII, constituent lead-lag `CAS_FROZEN`, intermarket shocks, NSE/BSE RSS filings)
  5. `calibration_memory` (Episodic analogues, detector circuit breaker, meta-labeler, conformal floor)
  6. `red_team_critic` (Heterogeneous model family Devil's Advocate with `NO_TRADE` / `UNAVAILABLE` abstention authority)
- **Research Lenses (Equity / Swing / Multi-Asset Only) — 13 Methodology Personas**:
  Keep `buffett`, `jhunjhunwala`, `lynch`, `soros`, `munger`, `forensic`, `minervini`, `wyckoff`, `oneil`, `taleb`, `kedia`, `simons`, `smc` strictly as **methodology frameworks** (never first-person impersonation) under explicit research presets (`breakout`, `options_sniper`, `multibagger`, `macro_regime`, `core_value`, `commodity_macro`, `currency_macro`). All research councils return `actionable: False`.
- **Bull vs Bear Heterogeneous Debate**: Uses distinct model families across Proposer, Red-Team Critic, and Judge when 2+ providers are configured (Groq / Gemini / NVIDIA NIM / OpenRouter), grounded Round-2 rebuttals with anti-sycophancy rules, and honest `NO_TRADE` / `NEUTRAL` outcomes.

### Stage 4 — Fund Manager Synthesis
- **Debate Facilitator**: Mediates points of contention across rounds (`BULL`, `BEAR`, `NEUTRAL`, or `NO_TRADE`).
- **Fund Manager / Risk Gate**: Final verdict (`BUY`, `STRONG_BUY`, `HOLD`, `SELL`, `STRONG_SELL`, `AVOID`, `NO_TRADE`), confidence score, disagreement entropy, canonical targets (`T1 +2R`, `T2 +4R`, `Runner +6R+`, `R:R >= 1:3.0`), and position size bounded by real `compute_allowed_actions(...)` constraints.
- **Deterministic Risk & Blueprint Grounding**: The Fund Manager and Persona Agents must NEVER invent arbitrary static stop-losses or assume legacy derivative contracts. All execution blueprints must be computed via [`engine.trade_plan.calculate_trade_plan`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/trade_plan.py) and [`engine.dynamic_risk.calculate_hierarchical_position_size`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/engine/dynamic_risk.py), strictly respecting expiry-dated canonical lot sizes ([`market.instruments.get_fno_lot_size`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/market/instruments.py)), `market.rule_schedule` cutoffs (Dec 7 CAS `15:30–15:40`, `15:45`/`15:30` split, `15:00–15:30` expiry VWAP), and Apr-2026 STT (`0.05%` Fut / `0.15%` Opt).
- **Note**: `agent/dag_orchestrator.py` is deprecated for live workflows in favor of `engine/council/`.

---

## Dual-LLM Routing & Model Selection (Verified Dec 2026)

Configured in `.env` and loaded via [`agent/core.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/core.py) / [`agent/providers_base.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/providers_base.py) / [`agent/llm_policy.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/llm_policy.py):

### Fast Extraction Layer (`AI_FAST_PROVIDER`, `AI_FAST_MODEL`)

Used for parallel Round-1 debate, alert scrutiny (`thinking_level="minimal"`, `cache_mode="off"`), and news sentiment classification.

| Provider | Recommended Models | Notes |
| :--- | :--- | :--- |
| **Groq** | `qwen/qwen3.8-27b` (tool-calling) | **Primary fast choice** — ~389ms latency, supports function calling |
| **Groq** | `openai/gpt-oss-20b`, `openai/gpt-oss-120b` | Fast fallback (pure text, no tools) |
| **Gemini** | `gemini-3.8-flash`, `gemini-3.5-flash-lite` | Uses `thinking_level`; 3.8 Flash promo ends 31 Dec 2026 (2x step-up on 1 Jan 2027); `gemini-3.1-flash-lite` retires 7 May 2027 |
| **NVIDIA NIM** | `nvidia/nemotron-3.5-lightning-30b-a3b`, `nvidia/nemotron-3.5-bolt-e4b` | Distinct family for heterogeneous Red-Team critique |

> **Deprecated / Shutting Down**: Never use `llama-3.3-70b-versatile`, `qwen/qwen3.6-27b`, `groq/compound-mini`, `claude-sonnet-4-5`, `claude-sonnet-4-7`, `claude-opus-4-5` (retires 22 Jan 2027), `gpt-5`/`o3` (shut down 11 Dec 2026), `tts-1`/`gpt-4o-mini-tts` (6 Jan 2027), **`gpt-4o`/`gpt-4.1` (14 Jan 2027)**, `gemini-4-argon` (auto-routes to `gemini-4-carbon` since 15 Dec 2026), or `gemini-3.1-flash-lite` (retires 7 May 2027).

### Deep Reasoning Layer (`AI_DEEP_PROVIDER`, `AI_DEEP_MODEL`)

Used for Facilitator debate synthesis and Fund Manager final verdict (distinct family from Fast layer for heterogeneous anti-groupthink routing).

| Provider | Recommended Models | Notes |
| :--- | :--- | :--- |
| **Gemini** | `gemini-3.8-flash` (promo ends 31 Dec 2026), `gemini-4-hydrogen` / `gemini-helium` | Pass `cache_mode="off"` on single-turn calls >= 4,096 tokens before 12 Jan 2027 (1.25x cache-write surcharge) |
| **Groq** | `openai/gpt-oss-120b` | 120B pure-text reasoning fallback |
| **NVIDIA NIM** | `nvidia/nemotron-3.5-super-vl-120b-a12b` | Distinct family judge / critic |
| **Anthropic** | `claude-sonnet-5-5`, `claude-haiku-5-5` | Distinct family option when `ANTHROPIC_API_KEY` set |
| **OpenAI** | `gpt-6-luna` | Replaces `gpt-4o` ahead of 14 Jan 2027 shutdown |

### Failover & Latency Safeguards

1. **Thread Execution Safety**: All debate futures wrapped in `try/except` with quantitative fallback defaults. 18.0s timeout per thread.
2. **Fast-Fail Auth**: Provider key errors (`api_key_invalid`, `401`) fail immediately — no retry storms.
3. **Multi-Key Pooling**: Comma-separated `GROQ_API_KEY=key1,key2` doubles throughput and provides automatic cooldown rotation.
4. **Instant SSE Progress**: Dispatch `type="debate_step", step="starting"` as Phase 2 begins to eliminate perceived UI freezes.

---

## Registered Agent Tools

All tools in [`agent/tools.py`](file:///c:/Users/brije/.gemini/antigravity/scratch/chanakya-trade/agent/tools.py):

| Tool | Purpose |
| :--- | :--- |
| `get_sector_rotation_matrix` | NSE sector RRG quadrants |
| `get_stock_sector_alignment` | Stock-to-sector tailwind scoring (0-100) |
| `audit_forensics` | Beneish M-Score, Altman Z-Score, Piotroski F-Score, pledging |
| `get_macro_snapshot` | Global macro metrics & sensitivities |
| `calculate_position_size` | ATR volatility risk-parity, Half-Kelly, F&O lot sizing |
| `get_quote` | Real-time stock quote (WebSocket → REST → yfinance) |
| `get_options_chain` | Full option chain with Greeks |
| `scan_multibagger_template` | Minervini 8-point, Weinstein Stage 2, VCP |
| `audit_portfolio_health` | Portfolio Doctor: Stage 4 dead-money, HHI, tax-loss harvesting |
| `search_stock_news` | Financial news, catalysts & geopolitical event search |

---

## Testing

```powershell
# Multi-agent & persona test suites
.venv\Scripts\pytest.exe tests/test_personas.py tests/test_persona_debate.py tests/test_smart_funnel.py -v

# Complete fast test suite (Windows, 4 workers)
.venv\Scripts\pytest.exe -n 4
```
