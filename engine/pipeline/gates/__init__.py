"""
engine/pipeline/gates/__init__.py — Composable deterministic Tier-1 gate pipeline.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Optional

from engine.pipeline.evaluation_receipt import EvaluationReceipt, GateBitmask
from engine.pipeline.gates.context import Tier1Context, run_init_integrity_gate
from engine.pipeline.gates.geometry_and_sl import run_geometry_and_sl_gates
from engine.pipeline.gates.regime_and_flow import run_regime_and_flow_gates
from engine.pipeline.gates.vix_and_options import run_vix_and_options_gates
from engine.pipeline.gates.options_and_zones import run_options_and_zones_gates
from engine.pipeline.gates.liquidity_and_mtf import run_liquidity_and_mtf_gates
from engine.pipeline.gates.benchmark_macro_equity import run_benchmark_macro_equity_gates
from engine.pipeline.gates.benchmark_macro_index import run_benchmark_macro_index_gates
from engine.pipeline.gates.orderflow_and_adr import run_orderflow_and_adr_gates
from engine.pipeline.gates.traps_exhaustion_friction import run_traps_exhaustion_friction_gates

Tier1GateFn = Callable[[Tier1Context], tuple[bool, str, dict[str, bool]]]

TIER1_GATE_PIPELINE: tuple[tuple[str, GateBitmask, Tier1GateFn], ...] = (
    ("init_integrity", GateBitmask.INIT_AND_INTEGRITY, run_init_integrity_gate),
    ("geometry_and_sl", GateBitmask.GEOMETRY_AND_SL, run_geometry_and_sl_gates),
    ("regime_and_flow", GateBitmask.REGIME_AND_FLOW, run_regime_and_flow_gates),
    ("vix_and_options", GateBitmask.VIX_AND_OPTIONS, run_vix_and_options_gates),
    ("options_and_zones", GateBitmask.OPTIONS_AND_ZONES, run_options_and_zones_gates),
    ("liquidity_and_mtf", GateBitmask.LIQUIDITY_AND_MTF, run_liquidity_and_mtf_gates),
    (
        "benchmark_macro_equity",
        GateBitmask.BENCHMARK_MACRO_EQUITY,
        run_benchmark_macro_equity_gates,
    ),
    ("benchmark_macro_index", GateBitmask.BENCHMARK_MACRO_INDEX, run_benchmark_macro_index_gates),
    ("orderflow_and_adr", GateBitmask.ORDERFLOW_AND_ADR, run_orderflow_and_adr_gates),
    (
        "traps_exhaustion_friction",
        GateBitmask.TRAPS_EXHAUSTION_FRICTION,
        run_traps_exhaustion_friction_gates,
    ),
)


def run_all_tier1_gates(
    auditor: Any,
    alert: Any,
    receipt: Optional[EvaluationReceipt] = None,
) -> tuple[bool, str, dict[str, bool]]:
    """Execute all Tier-1 deterministic gates sequentially, recording optional receipt telemetry."""
    ctx = Tier1Context(auditor=auditor, alert=alert)
    for stage_name, bit, gate_fn in TIER1_GATE_PIPELINE:
        t0 = time.perf_counter()
        ok, reason, flags = gate_fn(ctx)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if not ok:
            if receipt is not None:
                receipt.mark_gate_failed(stage_name, reason, elapsed_ms)
                receipt.sanity_flags = dict(flags)
            return False, reason, flags
        if receipt is not None:
            receipt.mark_gate_passed(bit, stage_name, elapsed_ms)
        if ctx.short_circuit is not None:
            sc_ok, sc_reason, sc_flags = ctx.short_circuit
            if receipt is not None:
                receipt.tier1_passed = sc_ok
                receipt.sanity_flags = dict(sc_flags)
            return sc_ok, sc_reason, sc_flags
    if receipt is not None:
        receipt.tier1_passed = True
        receipt.sanity_flags = dict(ctx.flags)
    return True, "", ctx.flags
