"""Wave 0/1/2 architectural SSOT, capability parity & DataHealthContract tests."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import pytest

from config.constants import IST, BarInterval, normalize_bar_interval
from config.env_flags import is_testing_env, safe_float, safe_int
from engine.capability_registry import CORE_READ_ONLY_CAPABILITIES
from market import session_guards as sg
from web.openclaw import MANIFEST


def test_bar_interval_ssot_normalization_and_guards():
    assert normalize_bar_interval("minute") == BarInterval.M1.value
    assert normalize_bar_interval("1minute") == BarInterval.M1.value
    assert normalize_bar_interval("m") == BarInterval.M1.value
    assert normalize_bar_interval("5") == BarInterval.M5.value
    assert normalize_bar_interval("5S") == BarInterval.S5.value
    assert normalize_bar_interval("1D") == BarInterval.DAY.value
    for invalid in ("", "NSE", "bse", "nfo", "MCX"):
        with pytest.raises(ValueError):
            normalize_bar_interval(invalid)


def test_env_flags_and_numeric_helpers(monkeypatch):
    assert is_testing_env() is True
    assert safe_float("12.5") == 12.5
    assert safe_float(float("nan"), default=-1.0) == -1.0
    assert safe_float(True, default=-1.0) == -1.0
    assert safe_int("42.9") == 42
    assert safe_int(False, default=-1) == -1


def test_session_guards_caching_and_test_isolation(monkeypatch):
    sg.reset_all()
    calls = {"n": 0}

    def fake_open(exch):
        calls["n"] += 1
        return exch == "NFO"

    monkeypatch.setattr("market.calendar.is_market_open", fake_open)
    assert sg.is_exchange_open_cached("NFO") is True
    assert sg.is_exchange_open_cached("NFO") is True
    assert calls["n"] == 1  # cached cleanly

    # In test runner, tick persistence stays allowed so warehouse unit tests work
    assert sg.should_persist_tick("NSE:NIFTY26DECFUT") is True
    sg.reset_all()


def test_capability_registry_parity_across_all_surfaces():
    """Every core read-only capability must stay registered in tools, skills router, OpenClaw, and MCP."""
    tools_src = Path("agent/tools.py").read_text(encoding="utf-8")
    skills_src = Path("web/routers/skills_fyers_edge.py").read_text(encoding="utf-8")
    mcp_src = Path("web/mcp.py").read_text(encoding="utf-8")
    openclaw_map = {s["name"]: s["path"] for s in MANIFEST.get("skills", [])}

    for cap in CORE_READ_ONLY_CAPABILITIES:
        assert f'"{cap.tool_name}"' in tools_src, f"Missing tool {cap.tool_name} in agent/tools.py"
        route_tail = cap.skill_path.removeprefix("/skills")
        assert f'@router.post("{route_tail}")' in skills_src, (
            f"Missing route {cap.skill_path} in skills_fyers_edge.py"
        )
        assert openclaw_map.get(cap.skill_name) == cap.skill_path, (
            f"OpenClaw mismatch for {cap.skill_name}: {openclaw_map.get(cap.skill_name)}"
        )
        if cap.mcp_uri:
            assert cap.mcp_uri in mcp_src, f"Missing MCP URI {cap.mcp_uri} in web/mcp.py"


def test_domain_barrels_and_module_line_ceilings():
    import engine.calibration as cal_pkg
    import engine.data_ops as ops_pkg

    assert callable(ops_pkg.evaluate_data_health_contract)
    assert callable(ops_pkg.backfill_5s_gap_window)
    assert callable(cal_pkg.load_meta_model)
    assert cal_pkg.shadow_evaluator is not None

    for rel in (
        "config/env_flags.py",
        "market/session_guards.py",
        "engine/data_health_contract.py",
        "engine/capability_registry.py",
        "engine/data_ops/__init__.py",
        "engine/calibration/__init__.py",
    ):
        assert len(Path(rel).read_text(encoding="utf-8").splitlines()) < 800, f"{rel} >= 800L"


def test_data_health_contract_structure_read_only():
    from engine.data_health_contract import evaluate_data_health_contract

    res = evaluate_data_health_contract(now_dt=datetime(2026, 12, 24, 22, 30, tzinfo=IST))
    assert res["status"] in ("OK", "WARN", "FAIL")
    assert res["checks_total"] == 9
    assert "eod_bars" in res["checks"]
    assert "jan2027_sensex_lot" in res["checks"]
    assert res["checks"]["jan2027_sensex_lot"]["status"] == "OK"


def test_cleanup_sidecar_bloat_reaps_absorbed_closed_part(tmp_path):
    import json
    from datetime import datetime
    from engine.tick_warehouse import TickWarehouse

    wh = TickWarehouse(base_dir=tmp_path)
    ts_closed = int(datetime(2026, 12, 11, 11, 0, tzinfo=IST).timestamp() * 1000)
    wh.record_option_chain_snapshot(
        underlying="NIFTY",
        contracts=[
            {
                "symbol": "NSE:NIFTY26D1525000CE",
                "expiry": "2026-12-15",
                "strike": 25000.0,
                "option_type": "CE",
                "last_price": 100.0,
                "oi": 1000,
                "volume": 500,
            }
        ],
        spot=25000.0,
        timestamp_ms=ts_closed,
    )
    oc_dir = tmp_path / "date=20261211" / "option_chains" / "NIFTY"
    part_file = next(oc_dir.glob("part-*.parquet"))
    # Simulate crashed unlink: merged file exists and manifest lists the stuck absorbed part
    merged_file = oc_dir / "merged-01797010971650842900.parquet"
    merged_file.write_bytes(part_file.read_bytes())
    (oc_dir / "merged-01797010971650842900.manifest.json").write_text(
        json.dumps({"merged_gen": 1797010971650842900, "absorbed": [part_file.name]}),
        encoding="utf-8",
    )
    (oc_dir / "compact.lock").write_bytes(b"")

    reaped = wh.cleanup_sidecar_bloat()
    assert not part_file.exists()
    assert reaped["manifests"] == 1
    assert reaped["closed_locks"] == 1


def test_tbt_depth_parser_module_ceiling_and_facade_parity():
    from market.fyers_tbt_manager import FyersTbtManager
    from types import SimpleNamespace

    assert len(Path("market/tbt_depth_parser.py").read_text(encoding="utf-8").splitlines()) < 800
    mgr = FyersTbtManager()
    mgr.reset_for_testing()
    depth = SimpleNamespace(
        bidprice=[100.0, 99.5, 99.0],
        askprice=[100.5, 101.0, 101.5],
        bidqty=[100, 150, 200],
        askqty=[100, 100, 100],
        bidordn=[2, 2, 2],
        askordn=[2, 2, 2],
        ltp=100.25,
    )
    parsed = mgr._parse_depth_object("NSE:NIFTY26DECFUT", depth)
    assert parsed["status"] == "LIVE"
    assert parsed["obi_50"] > 0
    assert parsed["spread"] == 0.5


def test_wave4_extracted_modules_ceiling_and_facade_parity():
    for rel in (
        "brokers/flattrade_parsers.py",
        "bot/telegram_formatting.py",
        "engine/alert_model_integrity.py",
        "engine/alert_model_expiry.py",
        "engine/alert_evaluator_drc.py",
    ):
        assert len(Path(rel).read_text(encoding="utf-8").splitlines()) < 800, rel

    from brokers.flattrade import (
        _compute_flattrade_ws_backoff,
        _encode_jdata_form,
        extract_noren_depth_levels,
    )
    from bot.telegram_bot import (
        _md_to_html,
        build_alert_execution_keyboard,
        format_telegram_push_payload,
        sanitize_reply_markup,
        sanitize_telegram_html,
    )
    from engine.alert_evaluator_drc import evaluate_dynamic_risk_compression
    from engine.alert_model_expiry import is_alert_expired
    from engine.alert_model_integrity import (
        normalize_alert_target_hierarchy,
        validate_alert_data_integrity,
    )

    assert callable(_compute_flattrade_ws_backoff)
    assert callable(_encode_jdata_form)
    bids, asks = extract_noren_depth_levels({"bp1": "100.5", "bq1": "10", "sp1": "101", "sq1": "5"})
    assert bids[0]["price"] == 100.5 and asks[0]["qty"] == 5
    assert "<b>hi</b>" in _md_to_html("**hi**")
    assert "&lt; 0.5%" in sanitize_telegram_html("<b>x</b> < 0.5%")
    assert callable(build_alert_execution_keyboard)
    assert callable(sanitize_reply_markup)
    assert callable(format_telegram_push_payload)
    assert callable(validate_alert_data_integrity)
    assert callable(normalize_alert_target_hierarchy)
    assert callable(is_alert_expired)
    assert callable(evaluate_dynamic_risk_compression)
