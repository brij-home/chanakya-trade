"""Validate Antigravity IDE workspace budget and ChanakyaTrade LLM token efficiency."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.encoding import fix_windows_console

fix_windows_console()


def _latest_antigravity_transcript_stats() -> dict | None:
    brain_root = Path.home() / ".gemini" / "antigravity" / "brain"
    if not brain_root.exists():
        return None
    logs = sorted(
        brain_root.glob("*/.system_generated/logs/transcript.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not logs:
        return None
    latest = logs[0]
    steps = []
    for line in latest.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "input_tokens" in row or "cache_read_tokens" in row:
            steps.append(row)
    if not steps:
        return None
    tot_in = sum(int(s.get("input_tokens", 0) or 0) for s in steps)
    tot_cache = sum(int(s.get("cache_read_tokens", 0) or 0) for s in steps)
    tot_out = sum(int(s.get("output_tokens", 0) or 0) for s in steps)
    return {
        "conversation_id": latest.parent.parent.parent.name,
        "planner_calls": len(steps),
        "turn1_input_tokens": int(steps[0].get("input_tokens", 0) or 0),
        "total_uncached_input": tot_in,
        "total_cache_read": tot_cache,
        "cache_hit_pct": round((tot_cache / max(1, tot_in + tot_cache)) * 100.0, 1),
        "total_output_and_thought": tot_out,
    }


def collect_report() -> dict:
    from agent.core import GROQ_CORE_TOOLS
    from agent.prompts import build_runtime_context_block, build_static_system_prompt
    from agent.token_efficiency import get_cache_telemetry_summary
    from agent.tools import build_registry

    agents_path = ROOT / "AGENTS.md"
    agents_bytes = agents_path.stat().st_size if agents_path.exists() else 0

    always_on_bytes = 0
    on_demand_bytes = 0
    for rule_file in sorted((ROOT / ".agents" / "rules").glob("*.md")):
        head = rule_file.read_text(encoding="utf-8")[:250]
        if "trigger: model_decision" in head or "trigger: glob" in head:
            on_demand_bytes += rule_file.stat().st_size
        else:
            always_on_bytes += rule_file.stat().st_size

    skill_sizes = {
        p.parent.name: p.stat().st_size
        for p in sorted((ROOT / ".agents" / "skills").glob("*/SKILL.md"))
    }

    static_prompt = build_static_system_prompt()
    runtime_tail = build_runtime_context_block()
    reg = build_registry()
    all_tools = reg.openai_schema()
    core_tools = reg.openai_schema(include=GROQ_CORE_TOOLS)

    return {
        "antigravity_workspace": {
            "agents_md_bytes": agents_bytes,
            "agents_md_cap_bytes": 24000,
            "agents_md_truncated": agents_bytes > 24000,
            "always_on_rules_bytes": always_on_bytes,
            "on_demand_rules_bytes": on_demand_bytes,
            "antigravityignore_present": (ROOT / ".antigravityignore").exists(),
            "hooks_present": (ROOT / ".agents" / "hooks.json").exists(),
            "skill_md_bytes": skill_sizes,
        },
        "chanakya_llm_stack": {
            "static_prompt_chars": len(static_prompt),
            "runtime_tail_chars": len(runtime_tail),
            "static_prefix_pct": round(
                len(static_prompt) / max(1, len(static_prompt) + len(runtime_tail)) * 100.0, 1
            ),
            "all_tools_count": len(all_tools),
            "all_tools_est_tokens": len(json.dumps(all_tools)) // 4,
            "core_tools_count": len(core_tools),
            "core_tools_est_tokens": len(json.dumps(core_tools)) // 4,
            "runtime_cache_telemetry": get_cache_telemetry_summary(),
        },
        "latest_antigravity_session": _latest_antigravity_transcript_stats(),
    }


def main() -> None:
    print(json.dumps(collect_report(), indent=2))


if __name__ == "__main__":
    main()
