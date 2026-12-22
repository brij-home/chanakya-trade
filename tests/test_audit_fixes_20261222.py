"""Regression guards for the 2026-12-22 deep system audit fixes."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent.persona_agent import _score_dimension
from agent.prompts.base_prompt import build_runtime_context_block, build_static_system_prompt
from agent.providers_anthropic import AnthropicProvider
from brokers.fyers_parts.gtt_and_smart import FyersGttAndSmartMixin
from config.constants import IST
from engine.alert_model import AutoAlert
from engine.detectors.index_directional_gates import get_cached_screener_alignment
from engine.pipeline.scrutiny_fallbacks import generate_quantitative_fallback
from engine.pipeline.scrutiny_validators import validate_sector_rrg_alignment_gate
from market.calendar import get_holiday_calendar_status, get_nearest_weekly_expiry, is_market_open
from market.feed_watchdog import has_recent_divergence_veto
from market.instruments import get_fno_lot_size


class TestCalendarAndLots2027:
    def test_2027_calendar_is_official_and_matches_nse_bse_circular(self) -> None:
        status = get_holiday_calendar_status(2027)
        assert status["verified"] is True
        assert status["status"] == "OFFICIAL"

        for hol in (
            date(2027, 1, 26),
            date(2027, 3, 10),
            date(2027, 3, 22),
            date(2027, 3, 26),
            date(2027, 4, 14),
            date(2027, 4, 15),
            date(2027, 4, 19),
            date(2027, 5, 17),
            date(2027, 6, 16),
        ):
            assert not is_market_open(
                ref_dt=datetime(hol.year, hol.month, hol.day, 10, 0, tzinfo=IST)
            ), hol

        # Wrong provisional dates removed (Mar 8 Mon and Mar 23 Tue are normal trading days)
        assert is_market_open(ref_dt=datetime(2027, 3, 8, 10, 0, tzinfo=IST))
        assert is_market_open(ref_dt=datetime(2027, 3, 23, 10, 0, tzinfo=IST))

    def test_sensex_weekly_expiry_rolls_back_on_2027_04_15(self) -> None:
        # Apr 14 (Ambedkar Jayanti) & Apr 15 (Ram Navami) both closed -> rolls back to Tue Apr 13
        exp = get_nearest_weekly_expiry("SENSEX", ref_date=date(2027, 4, 12))
        assert exp == date(2027, 4, 13)

    def test_sensex_lot_size_effective_dated_and_undated_post_jan2027(self) -> None:
        assert get_fno_lot_size("SENSEX", expiry_date=date(2026, 12, 24)) == 20
        assert get_fno_lot_size("SENSEX", expiry_date=date(2027, 1, 28)) == 25
        with patch("market.instruments.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2027, 1, 4, 10, 0, tzinfo=IST)
            assert get_fno_lot_size("SENSEX") == 25


class TestBrokerAndWatchdogFixes:
    def test_is_bfo_contract_handles_unprefixed_symbol_without_type_error(self) -> None:
        fake_inst = MagicMock(exchange="BFO", segment="FNO")
        with patch("market.instruments.resolve_canonical_instrument", return_value=fake_inst):
            assert FyersGttAndSmartMixin._is_bfo_contract(
                "SENSEX27JAN84000CE", "SENSEX27JAN84000CE"
            )

    def test_watchdog_divergence_veto_not_masked_by_primary_outage(self) -> None:
        report = {
            "standby_provider": "flattrade",
            "status": "PRIMARY_OUTAGE_DETECTED",
            "comparisons": [
                {"symbol": "NIFTY", "status": "PRIMARY_STALE_OR_OUTAGE"},
                {"symbol": "BANKNIFTY", "status": "DIVERGENCE_WARNING"},
            ],
        }
        with patch("market.feed_watchdog._LAST_WATCHDOG_REPORT", (1e18, report)):
            assert has_recent_divergence_veto("flattrade") is True


class TestAiAndPromptFixes:
    def test_anthropic_cache_mode_off_omits_cache_control(self) -> None:
        sys_p, tools = AnthropicProvider._build_anthropic_cached_payload(
            "static sys", [{"name": "t1"}], cache_mode="off"
        )
        assert sys_p == "static sys"
        assert "cache_control" not in tools[0]

        sys_on, tools_on = AnthropicProvider._build_anthropic_cached_payload(
            "static sys", [{"name": "t1"}], cache_mode="auto"
        )
        assert isinstance(sys_on, list) and "cache_control" in sys_on[0]
        assert "cache_control" in tools_on[0]

    def test_persona_options_dimension_does_not_fabricate_pcr_1(self) -> None:
        brief = {"options": {"atm_iv": 14.5, "gex": 120.0}, "technicals": {}}
        assert _score_dimension("options", brief) is None

    def test_prompt_static_has_no_stale_sensex_20_and_runtime_has_dynamic_lots(self) -> None:
        static = build_static_system_prompt()
        assert "SENSEX=20" not in static
        runtime = build_runtime_context_block()
        assert "Non-expiring F&O close:" in runtime
        assert "NIFTY=65" in runtime


class TestDirectionalSymmetryAndPolicyFixes:
    def test_screener_alignment_neutral_is_zero_and_short_covering_not_bearish(self) -> None:
        fake_ctx = {
            "provenance": "REAL/LIVE",
            "fut_oi_bias": "",
            "opt_flow_bias": "SHORT_COVERING",
            "hot_contracts": [],
            "matched_screens": [],
        }
        with patch(
            "market.fyers_screener_funnel.get_cached_screener_symbol_context",
            return_value=fake_ctx,
        ):
            assert (
                get_cached_screener_alignment(clean_sym="NIFTY", direction="BULLISH")["conf_delta"]
                == 2
            )
            assert (
                get_cached_screener_alignment(clean_sym="NIFTY", direction="BEARISH")["conf_delta"]
                == 0
            )
            assert (
                get_cached_screener_alignment(clean_sym="NIFTY", direction="NEUTRAL")["conf_delta"]
                == 0
            )

    def test_scrutiny_fallback_neutral_does_not_enter_bullish_branch(self) -> None:
        class _Res:
            def __init__(self, **kw):
                self.__dict__.update(kw)

        alert = SimpleNamespace(
            alert_type="DEFINED_RISK_NEUTRAL",
            symbol="NIFTY",
            direction="NEUTRAL",
            exchange="NFO",
            segment="FNO_INDEX",
            option_type="",
            contract_symbol="",
            ltp=24500.0,
            stop_loss=20.0,
            target_level=10.0,
            headline="Iron Condor",
            summary="Neutral range",
            actionable_plan={
                "action": "EXECUTE_IRON_CONDOR",
                "preferred_vehicle": "DEFINED_RISK_SPREAD",
            },
            metrics={"nifty_change_pct": -0.8},
        )
        res = generate_quantitative_fallback(
            alert,
            {"nifty_change_pct": -0.8},
            result_cls=_Res,
        )
        assert res.status == "QUANT_VERIFIED"
        assert "neutral" in res.logic_confirmation.lower()

    def test_gate23_pe_decoupled_uses_negative_sector_rs(self) -> None:
        fake_tw = MagicMock(
            status="OK",
            quadrant="LEADING",
            rs_momentum=103.0,
            intraday_alignment="INTRADAY_BULLISH_DIVERGENCE",
            intraday_rs=1.5,
            sector="IT",
            rs_ratio=102.0,
        )
        alert = MagicMock(option_type="PE", segment="FNO_STOCK")
        with patch("analysis.sector_rotation.get_stock_tailwind", return_value=fake_tw):
            ok_pos, _, _ = validate_sector_rrg_alignment_gate(
                alert=alert,
                clean_sym="INFY",
                sym="INFY",
                direction="BEARISH",
                metrics_dict={"sector_rs": 2.0},
                is_non_equity_desk=False,
                is_index_sym=False,
                flags={},
            )
            ok_neg, _, _ = validate_sector_rrg_alignment_gate(
                alert=alert,
                clean_sym="INFY",
                sym="INFY",
                direction="BEARISH",
                metrics_dict={"sector_rs": -2.0},
                is_non_equity_desk=False,
                is_index_sym=False,
                flags={},
            )
        assert ok_pos is False
        assert ok_neg is True

    def test_velocity_gate_source_has_no_ce_pe_substring_collision(self) -> None:
        src = Path("engine/pipeline/gates/traps_exhaustion_friction.py").read_text(encoding="utf-8")
        assert '"CE" in type_str' not in src
        assert '"PE" in type_str' not in src
        assert src.count('return True, "", flags') == 1

    def test_gamma_blast_carry_uses_valid_auto_alert_fields(self) -> None:
        src = Path("engine/detectors/gamma_blast_carry.py").read_text(encoding="utf-8")
        assert "timestamp=" not in src
        assert "created_at=" in src
        assert 'stage="SHADOW"' in src
        assert "exchange=_carry_exch" in src
        # Ensure AutoAlert itself accepts those exact kwargs
        a = AutoAlert(
            alert_id="aa-test-carry-20261222",
            symbol="NIFTY",
            exchange="NFO",
            alert_type="GAMMA_BLAST_30M_CARRY",
            stage="SHADOW",
            direction="BULLISH",
            segment="FNO_INDEX",
            headline="test",
            summary="test",
            ltp=24500.0,
            trigger_level=24500.0,
            stop_loss=50.0,
            target_level=120.0,
            confidence=75,
            created_at="2026-12-22 10:00:00 IST",
        )
        assert a.stage == "SHADOW"


class TestPass2SymmetryGreeksAndInfra:
    def test_mwpl_watch_tier_uses_60_pct_policy(self) -> None:
        from market.fno_ban import evaluate_mwpl_risk_tier

        with patch("market.fno_ban.is_in_fno_ban", return_value=False):
            tier_61 = evaluate_mwpl_risk_tier("RELIANCE", futeq_util_pct=61.0)
            tier_59 = evaluate_mwpl_risk_tier("RELIANCE", futeq_util_pct=59.0)
        assert tier_61["tier"] == "ELEVATED_MWPL_WATCH"
        assert tier_61["lot_scale"] == 0.75
        assert tier_59["tier"] != "ELEVATED_MWPL_WATCH"

    def test_vectorized_greeks_skips_missing_iv_and_expiry_without_nan(self) -> None:
        import math
        from market.vectorized_greeks import vectorized_compute_gex

        chain = [
            {
                "strike": 24500,
                "option_type": "CE",
                "oi": 10000,
                "iv": 0.0,
                "gamma": 0.0,
                "expiry": "2026-12-29",
            },
            {
                "strike": 24500,
                "option_type": "PE",
                "oi": 10000,
                "iv": 15.0,
                "gamma": 0.0,
                "expiry": "",
            },
            {
                "strike": 24500,
                "option_type": "CE",
                "oi": 10000,
                "iv": 0.0,
                "gamma": 0.001,
                "expiry": "2026-12-29",
            },
        ]
        res = vectorized_compute_gex(chain, spot=24500.0, underlying="NIFTY", lot_size=65)
        assert math.isfinite(res["net_gex"])
        assert math.isfinite(res["net_dex"])
        assert math.isfinite(res["net_vanna_cr"])
        assert math.isfinite(res["net_charm_cr"])
        # Only row 3 (broker gamma + valid expiry) contributes positive call GEX
        assert res["call_gex"] > 0

    def test_confluence_engine_preserves_opposing_gap_penalty(self) -> None:
        src = Path("engine/confluence_engine.py").read_text(encoding="utf-8")
        assert "total_score += f1_score" in src
        assert "total_score += max(0.0, f1_score)" not in src

    def test_market_regime_gate_tide_is_symmetric(self) -> None:
        from engine.market_regime_gate import evaluate_index_tide_gate

        bull_q = SimpleNamespace(last_price=24600.0, vwap=24500.0, change_pct=0.25)
        bear_q = SimpleNamespace(last_price=24400.0, vwap=24500.0, change_pct=-0.25)
        r_bear = evaluate_index_tide_gate(
            "RELIANCE", "BEARISH", rvol=1.0, quotes_map={"NIFTY": bull_q}
        )
        r_bull = evaluate_index_tide_gate(
            "RELIANCE", "BULLISH", rvol=1.0, quotes_map={"NIFTY": bear_q}
        )
        assert r_bear.is_vetoed is True
        assert r_bull.is_vetoed is True

    def test_flattrade_rate_gate_fails_closed_and_maps_endpoints(self) -> None:
        src = Path("brokers/flattrade.py").read_text(encoding="utf-8")
        assert '"EODChartData"' in src
        assert '"GetOptionChain"' in src
        assert '"SingleOrdHist"' in src
        assert "acquired = False" in src

    def test_telemetry_ipc_single_flight_and_bounded_poll_set(self) -> None:
        ipc_src = Path("engine/telemetry_ipc.py").read_text(encoding="utf-8")
        sr_src = Path("web/routers/stream_router.py").read_text(encoding="utf-8")
        assert "_IPC_INFLIGHT" in ipc_src
        assert "_MAX_PRICE_POLL_SYMBOLS" in sr_src

    def test_market_lake_has_hive_partition_pruning(self) -> None:
        src = Path("storage/market_lake.py").read_text(encoding="utf-8")
        assert "CAST(year AS INTEGER) > ?" in src
        assert "if next(ds_dir.glob(" in src
        assert "def _get_duckdb(" in src


class TestPass3HardeningAndSymmetry:
    def test_flattrade_ws_connected_and_co_bo_ioc_guards(self) -> None:
        from brokers.base import OrderRequest
        from brokers.flattrade import FlattradeAPI
        import pytest

        src = Path("brokers/flattrade.py").read_text(encoding="utf-8")
        assert "self._ws_connected: bool = False" in src
        assert "self.token_file.unlink()" in src
        assert "TOKEN_FILE.unlink()" not in src

        api = FlattradeAPI(user_id="U1", password="", totp_secret="", api_key="", api_secret="")
        assert api._ws_connected is False
        with pytest.raises(ValueError, match="CO"):
            api.place_order(
                OrderRequest(
                    symbol="RELIANCE",
                    exchange="NSE",
                    transaction_type="BUY",
                    quantity=1,
                    order_type="LIMIT",
                    product="CO",
                    price=100.0,
                )
            )
        with pytest.raises(ValueError, match="IOC"):
            api.place_order(
                OrderRequest(
                    symbol="CRUDEOIL",
                    exchange="MCX",
                    transaction_type="BUY",
                    quantity=1,
                    order_type="LIMIT",
                    product="MIS",
                    validity="IOC",
                    price=6000.0,
                )
            )

    def test_select_and_risk_symmetric_open_drive_and_htf_check(self) -> None:
        src = Path("engine/detectors/index_directional_stages/select_and_risk.py").read_text(
            encoding="utf-8"
        )
        assert "_open_drive_sigs" in src
        assert "mtf_15m_pe" in src

    def test_gate22_breakdown_matches_breakout_rvol_fields_and_exemptions(self) -> None:
        src = Path("engine/pipeline/scrutiny_validators.py").read_text(encoding="utf-8")
        assert '"INITIAL_BALANCE_BREAKDOWN"' in src
        assert '"INTRADAY_BREAKDOWN_SPARK"' in src

    def test_no_silent_except_pass_in_audited_modules(self) -> None:
        for rel in (
            "engine/alert_postmortem_runner.py",
            "engine/edge_playbook.py",
            "engine/council/aggregator.py",
        ):
            text = Path(rel).read_text(encoding="utf-8")
            assert "except Exception:\n                    pass" not in text
            assert "except Exception:\n        pass" not in text

    def test_app_jsx_subscribes_to_ws_health_circuit_breaker(self) -> None:
        src = Path("macos-app/src/renderer/src/App.jsx").read_text(encoding="utf-8")
        assert "useWsHealthStore((s) => s.circuitOpenUntil)" in src
        assert "Date.now() >= wsCircuitOpenUntil" in src


class TestPass4SymmetrySizerAndFastJson:
    def test_patterns_breakout_clean_bear_routine_and_symmetric_mom(self) -> None:
        src = Path("engine/detectors/index_directional_stages/patterns_breakout.py").read_text(
            encoding="utf-8"
        )
        assert "(spec.is_bullish or st.cand_pchange >= -2.0)" not in src
        # Dead bullish tag must not appear inside bearish routine set
        routine_block = src.split("routine = (", 1)[1].split("struct_b =", 1)[0]
        bear_block = routine_block.split("else {", 1)[1]
        assert '"TREND_PULLBACK_RECLAIM"' not in bear_block

    def test_options_momentum_pe_mirrors_obv_div_and_sector_support(self) -> None:
        src = Path("engine/detectors/options_momentum.py").read_text(encoding="utf-8")
        assert 'elif _obv.divergence == "BULLISH_DIVERGENCE":' in src
        assert 'align in ("HEADWIND", "SEVERE_HEADWIND")' in src
        assert "expiring_index=bool(is_idx and is_zero_dte_pm)" in src

    def test_position_sizer_scales_by_mwpl_risk_tier(self) -> None:
        from engine.position_sizer import calculate_position_size_for_alert

        with patch(
            "market.fno_ban.evaluate_mwpl_risk_tier",
            return_value={
                "symbol": "RELIANCE",
                "tier": "IMMINENT_BAN_RISK",
                "mwpl_utilization_pct": 88.0,
                "lot_scale": 0.50,
                "allow_fresh_entry": True,
            },
        ):
            res = calculate_position_size_for_alert(
                alert_type="OPTIONS_MOMENTUM",
                symbol="RELIANCE",
                entry_price=2800.0,
                stop_loss=2750.0,
                capital=1_000_000.0,
                max_risk_pct=1.5,
                is_fno=True,
            )
        assert "MWPL IMMINENT_BAN_RISK" in res.notes

    def test_fast_json_response_serializes_cleanly(self) -> None:
        from web.fast_json import FastJSONResponse

        resp = FastJSONResponse({"status": "ok", "n": 42})
        assert resp.media_type == "application/json"
        assert b'"status":"ok"' in resp.body.replace(b" ", b"")


class TestPass6PolishAndHardening:
    def test_telegram_blocks_synthetic_payloads_outside_test_env(self) -> None:
        src = Path("bot/telegram_bot.py").read_text(encoding="utf-8")
        assert '"SYNTHETIC_TEST"' in src
        assert "Blocked explicit synthetic/test payload from production channel." in src

    def test_fyers_sector_heatmap_labels_flat_as_neutral(self) -> None:
        src = Path("brokers/fyers_parts/analytics.py").read_text(encoding="utf-8")
        assert '("BEARISH" if chg_pct < 0 else "NEUTRAL")' in src

    def test_telemetry_ipc_server_uses_bounded_executor(self) -> None:
        src = Path("engine/telemetry_ipc.py").read_text(encoding="utf-8")
        assert "ThreadPoolExecutor(max_workers=4" in src

    def test_live_pretrade_fetches_uncached_funds(self) -> None:
        src = Path("engine/oms_core/exec_guards.py").read_text(encoding="utf-8")
        assert "get_cached_broker_funds(_ctx_broker, max_age=0.0)" in src

    def test_position_sizer_supports_event_lot_scale(self) -> None:
        from engine.position_sizer import calculate_position_size_for_alert

        res = calculate_position_size_for_alert(
            alert_type="OPTIONS_MOMENTUM",
            symbol="NIFTY",
            entry_price=24500.0,
            stop_loss=24450.0,
            capital=2_000_000.0,
            max_risk_pct=1.5,
            is_fno=True,
            event_lot_scale=0.50,
        )
        assert "[Event Shield] Applied 0.50x lot scale." in res.notes

    def test_patterns_reversal_vwap_breakdown_mirrors_breakout(self) -> None:
        src = Path("engine/detectors/index_directional_stages/patterns_reversal.py").read_text(
            encoding="utf-8"
        )
        assert "b_c <= eff_vwap * 1.0005" in src
        assert "(b_h - b_c) / b_rng >= 0.35" in src

    def test_portfolio_view_has_no_window_confirm(self) -> None:
        src = Path("macos-app/src/renderer/src/components/Views/PortfolioView.jsx").read_text(
            encoding="utf-8"
        )
        assert "window.confirm(" not in src
