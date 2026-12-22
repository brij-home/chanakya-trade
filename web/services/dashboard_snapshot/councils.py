"""Council aggregation helpers extracted from dashboard_snapshot.personas."""

from __future__ import annotations

from typing import Any

COUNCIL_SPECS: list[dict[str, Any]] = [
    {
        "id": "breakout",
        "name": "Breakout Council",
        "icon": "🚀",
        "desc": "Minervini + Wyckoff + O'Neil + Forensic Auditor",
        "badge": "MOMENTUM",
        "members": ["minervini", "wyckoff", "oneil", "forensic"],
    },
    {
        "id": "options_sniper",
        "name": "Options Sniper",
        "icon": "🎯",
        "desc": "SMC + Taleb + Simons",
        "badge": "DEFINED-RISK",
        "members": ["smc", "taleb", "simons"],
    },
    {
        "id": "multibagger",
        "name": "Multibagger Hub",
        "icon": "💎",
        "desc": "Kedia + Buffett + Munger + Jhunjhunwala + Forensic",
        "badge": "COMPOUNDER",
        "members": ["kedia", "buffett", "munger", "jhunjhunwala", "forensic"],
    },
    {
        "id": "macro_regime",
        "name": "Macro Regime",
        "icon": "🐂",
        "desc": "Soros + Jhunjhunwala + Simons + Forensic",
        "badge": "INSTITUTIONAL",
        "members": ["soros", "jhunjhunwala", "simons", "forensic"],
    },
    {
        "id": "core_value",
        "name": "Core Value Moat",
        "icon": "🐂",
        "desc": "Buffett + Munger + Lynch + Forensic",
        "badge": "DEFENSIVE",
        "members": ["buffett", "munger", "lynch", "forensic"],
    },
]


def build_councils(
    setup_sym: str,
    persona_lookup: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Aggregate member persona confidences into canonical dashboard council verdicts."""
    councils: list[dict[str, Any]] = []
    for c in COUNCIL_SPECS:
        confs = [
            persona_lookup[m]["confidence"]
            for m in c["members"]
            if m in persona_lookup and persona_lookup[m].get("confidence") is not None
        ]
        if not confs:
            c_score = None
            c_verdict = "UNAVAILABLE"
        else:
            c_score = int(sum(confs) / len(confs))
            if c_score >= 75:
                c_verdict = "BULLISH CONFLUENCE"
            elif c_score >= 60:
                c_verdict = "MODERATE CONFLUENCE"
            elif c_score >= 45:
                c_verdict = "NEUTRAL / BALANCED"
            else:
                c_verdict = "CAUTION / BEARISH BIAS"

        member_summaries = [
            f"{persona_lookup[m]['name']}: {persona_lookup[m]['verdict']}"
            for m in c["members"]
            if m in persona_lookup
        ]
        score_disp = f"{c_score}/100" if c_score is not None else "Unavailable"
        c_thesis = (
            f"{c['name']} quantitative confluence on {setup_sym}: Conviction score {score_disp} ({c_verdict}). "
            + "Specialist inputs: "
            + "; ".join(member_summaries)
            + "."
        )
        councils.append(
            {
                **c,
                "score": c_score,
                "verdict": c_verdict,
                "thesis": c_thesis,
            }
        )
    return councils
