## What does this PR do?

<!-- One or two sentences. Focus on the why, not just the what. -->

## Related issue

<!-- Link the issue this PR addresses, e.g. Closes #123 -->

## Risk Classification

Select the highest applicable level (mandatory `lint`, `security-audit`, and `verified-market-safety` checks always run):

- [ ] **LOW** — Docs / nonfunctional prose outside `AGENTS.md` and `.agents/`
- [ ] **MEDIUM** — Isolated UI (`macos-app/`) changes
- [ ] **HIGH** — Market data, analysis, core engine, API, tests, or dependencies
- [ ] **CRITICAL** — Order execution, auth, risk controls, credentials, broker adapters, or CI/security workflows

## How to test

<!-- Steps a reviewer can follow to verify the change works. -->

1.
2.

## Checklist

- [ ] Relevant tests pass locally (`tests/test_verified_market_safety.py`, `tests/test_system_invariants_guard.py`, and affected suites)
- [ ] `ruff check .` and `ruff format --check .` pass (plus `npm run lint:hooks && npm run lint:biome && npm test` if `macos-app/` changed)
- [ ] New behaviour / bug fix is covered by regression tests (including negative / fail-closed paths)
- [ ] No secrets, API keys, tokens, or `.env` files committed
- [ ] No silent `except: pass`, synthetic market fallbacks, or naive `datetime.now()` introduced
