"""
alpha/live_bridge.py
────────────────────
Phase C Selective, Feature-Flagged Live Event-Bus Alpha Sleeve Consumer.

Wires ONLY passing (promoted) Phase C alpha sleeves into ``engine/auto_alert_engine.py``
consuming strictly from ``market/event_bus.py`` behind per-sleeve feature flags:
  * ``ALPHA_SLEEVE_<NAME>_ENABLED=false`` by default (zero behavior change until opted in).
  * Enforces Phase C OOS Profit Factor >= 1.35 qualification: any sleeve marked
    ``PARKED_UNQUALIFIED`` in persisted OOS calibration (or unpromoted) is rejected
    even if its env flag is set, unless explicit research override is supplied.
  * Strictly ``SHADOW``-only (never triggers real orders; blocks LIVE mode activation
    until Phase D burn-in completes).
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime
from typing import Any, Callable, Optional

import pandas as pd

from alpha.dispersion import evaluate_dispersion_sleeve
from alpha.meta_model import LGBMPurgedMetaArtifact, load_persisted_meta_artifact
from alpha.pairs_kalman import evaluate_kalman_pair
from alpha.regime_hmm import CausalMarkovRegimeModel
from alpha.vrp import evaluate_vrp_sleeve
from config.constants import IST
from engine.alert_identity import canonical_alert_symbol, generate_alert_id
from engine.modes import get_trading_mode
from market.event_bus import BarEvent, MarketEventBus, OptionChainEvent, get_market_event_bus
from market.rule_schedule import is_cas_window

logger = logging.getLogger("alpha.live_bridge")

KNOWN_ALPHA_SLEEVES: tuple[str, ...] = ("VRP", "DISPERSION", "PAIRS_KALMAN")
_TRUE_SENTINELS = {"1", "true", "yes", "on"}


def is_alpha_sleeve_flag_enabled(sleeve: str) -> bool:
    """Return True only when `ALPHA_SLEEVE_<NAME>_ENABLED` is explicitly true (default False)."""
    key = f"ALPHA_SLEEVE_{str(sleeve or '').upper().strip()}_ENABLED"
    return os.environ.get(key, "false").strip().lower() in _TRUE_SENTINELS


def is_alpha_sleeve_qualified(
    sleeve: str,
    *,
    artifact: Optional[LGBMPurgedMetaArtifact] = None,
) -> tuple[bool, str]:
    """
    Verify sleeve passed Phase C OOS gate (`PROMOTED_SHADOW` & PF >= 1.35) and runtime mode
    respects SHADOW-only gate until Phase D burn-in passes.
    """
    sleeve_u = str(sleeve or "").upper().strip()
    if sleeve_u not in KNOWN_ALPHA_SLEEVES:
        return False, f"Unknown alpha sleeve: {sleeve_u}"

    if not is_alpha_sleeve_flag_enabled(sleeve_u):
        return False, f"Feature flag ALPHA_SLEEVE_{sleeve_u}_ENABLED is false"

    # SHADOW-only invariant until Phase D burn-in qualification
    try:
        mode = str(get_trading_mode().name).upper()
    except Exception:
        mode = str(os.environ.get("TRADING_MODE", "SIMULATE")).upper()
    phase_d_ok = (
        os.environ.get("PHASE_D_ALPHA_BURNIN_PASSED", "").strip().lower() in _TRUE_SENTINELS
    )
    if mode == "EXECUTE" and not phase_d_ok:
        return False, "Blocked in EXECUTE mode until Phase D SHADOW burn-in passes"

    art = artifact if artifact is not None else load_persisted_meta_artifact()
    if art is None:
        return False, "No persisted Phase C calibration artifact found"

    promoted = {str(s).upper() for s in (art.promoted_sleeves or ())}
    parked = {str(s).upper() for s in (art.parked_sleeves or ())}
    if sleeve_u in parked or sleeve_u not in promoted:
        return False, f"Sleeve {sleeve_u} parked/unqualified by Phase C OOS gate"

    return True, "QUALIFIED_SHADOW_ENABLED"


class AlphaEventBusConsumer:
    """
    Stateful non-blocking consumer attaching to `MarketEventBus` to score enabled,
    Phase-C-promoted alpha sleeves cleanly for `AutoAlertEngine`.
    """

    def __init__(
        self,
        *,
        bus: Optional[MarketEventBus] = None,
        on_candidate_alert: Optional[Callable[[dict[str, Any]], None]] = None,
        max_bar_history: int = 120,
    ) -> None:
        self._bus = bus
        self._on_candidate_alert = on_candidate_alert
        self._max_bar_history = max(40, int(max_bar_history))
        self._lock = threading.Lock()
        self._bars_by_symbol: dict[str, pd.DataFrame] = {}
        self._chains_by_symbol: dict[str, OptionChainEvent] = {}
        self._emitted_signals: list[dict[str, Any]] = []
        self._unsubscribes: list[Callable[[], None]] = []

    def attach(self, bus: Optional[MarketEventBus] = None) -> None:
        target = bus or self._bus or get_market_event_bus()
        self._bus = target
        self.detach()
        self._unsubscribes = [
            target.subscribe(BarEvent, self.on_bar_event),
            target.subscribe(OptionChainEvent, self.on_option_chain_event),
        ]

    def detach(self) -> None:
        for unsub in self._unsubscribes:
            try:
                unsub()
            except Exception as exc:
                logger.debug("[AlphaEventBusConsumer] Unsubscribe note: %s", exc)
        self._unsubscribes = []

    def on_bar_event(self, ev: BarEvent) -> None:
        sym = canonical_alert_symbol(ev.symbol)
        ts = pd.Timestamp(ev.ts)
        if ts.tz is not None:
            ts = ts.tz_localize(None)
        row = pd.DataFrame(
            [
                {
                    "open": float(ev.open),
                    "high": float(ev.high),
                    "low": float(ev.low),
                    "close": float(ev.close),
                    "volume": float(ev.volume),
                }
            ],
            index=[ts],
        )
        with self._lock:
            prev = self._bars_by_symbol.get(sym)
            if prev is None or prev.empty:
                merged = row
            else:
                merged = pd.concat([prev, row])
                merged = merged[~merged.index.duplicated(keep="last")].sort_index()
            if len(merged) > self._max_bar_history:
                merged = merged.tail(self._max_bar_history)
            self._bars_by_symbol[sym] = merged

    def on_option_chain_event(self, ev: OptionChainEvent) -> None:
        und = canonical_alert_symbol(ev.underlying)
        with self._lock:
            self._chains_by_symbol[und] = ev

    def evaluate_enabled_sleeves(
        self,
        *,
        artifact: Optional[LGBMPurgedMetaArtifact] = None,
        as_of: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        """Evaluate only feature-flagged + Phase-C-promoted sleeves over buffered bus state."""
        ref_dt = as_of or datetime.now(IST)
        eff_art = artifact if artifact is not None else load_persisted_meta_artifact()
        candidates: list[dict[str, Any]] = []

        with self._lock:
            bars_snap = {k: v.copy() for k, v in self._bars_by_symbol.items()}
            chains_snap = dict(self._chains_by_symbol)

        # 1. VRP Sleeve
        vrp_ok, _ = is_alpha_sleeve_qualified("VRP", artifact=eff_art)
        if vrp_ok:
            for und, chain in chains_snap.items():
                bars_df = bars_snap.get(und)
                if bars_df is None or len(bars_df) < 25:
                    continue
                ivs = [
                    float(c["iv"])
                    for c in (chain.contracts or ())
                    if c.get("iv") is not None and float(c["iv"]) > 0
                ]
                if not ivs:
                    continue
                atm_iv = float(sum(ivs) / len(ivs))
                regime_lbl = "BALANCED_CHOP"
                if len(bars_df) >= 45:
                    try:
                        rm = CausalMarkovRegimeModel().fit(bars_df)
                        regime_lbl = rm.classify_latest(bars_df).regime
                    except Exception as exc_reg:
                        logger.debug(
                            "[AlphaEventBusConsumer] Regime fit skipped on %s: %s", und, exc_reg
                        )
                exch = "BFO" if und in ("SENSEX", "BANKEX") else "NFO"
                vrp_sig = evaluate_vrp_sleeve(
                    symbol=und,
                    bars_df=bars_df,
                    iv_atm_30d=atm_iv,
                    regime=regime_lbl,
                    exchange=exch,
                )
                if vrp_sig.status == "ACTIVE":
                    cand = {
                        "alert_id": generate_alert_id(und, "ALPHA_VRP", variant=vrp_sig.structure),
                        "sleeve": "VRP",
                        "symbol": und,
                        "exchange": exch,
                        "structure": vrp_sig.structure,
                        "vehicle": vrp_sig.vehicle,
                        "edge_score": vrp_sig.edge_score,
                        "ltp": float(chain.spot_price),
                        "rationale": vrp_sig.rationale,
                        "execution_mode_scope": "SHADOW_ONLY",
                        "ts": ref_dt.isoformat(),
                    }
                    candidates.append(cand)

        # 2. Dispersion Sleeve (respecting strict SEBI CAS cash freeze)
        disp_ok, _ = is_alpha_sleeve_qualified("DISPERSION", artifact=eff_art)
        if disp_ok and not is_cas_window(ref_dt):
            const_closes = {
                s: df["close"]
                for s, df in bars_snap.items()
                if s not in ("NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX", "BANKEX") and len(df) >= 20
            }
            if len(const_closes) >= 3:
                for und, chain in chains_snap.items():
                    ivs = [
                        float(c["iv"])
                        for c in (chain.contracts or ())
                        if c.get("iv") is not None and float(c["iv"]) > 0
                    ]
                    if not ivs:
                        continue
                    disp_sig = evaluate_dispersion_sleeve(
                        index_symbol=und,
                        index_iv=float(sum(ivs) / len(ivs)),
                        constituent_closes=const_closes,
                        as_of=ref_dt,
                    )
                    if disp_sig.status == "ACTIVE":
                        candidates.append(
                            {
                                "alert_id": generate_alert_id(
                                    und, "ALPHA_DISPERSION", variant=disp_sig.structure
                                ),
                                "sleeve": "DISPERSION",
                                "symbol": und,
                                "exchange": "BFO" if und in ("SENSEX", "BANKEX") else "NFO",
                                "structure": disp_sig.structure,
                                "vehicle": disp_sig.vehicle,
                                "edge_score": disp_sig.edge_score,
                                "ltp": float(chain.spot_price),
                                "rationale": disp_sig.rationale,
                                "execution_mode_scope": "SHADOW_ONLY",
                                "ts": ref_dt.isoformat(),
                            }
                        )

        # 3. Pairs Kalman Sleeve (NSE:EQ cash only under ZERO_FUTURES_POLICY)
        pair_ok, _ = is_alpha_sleeve_qualified("PAIRS_KALMAN", artifact=eff_art)
        if pair_ok:
            for sym_a, sym_b in (("HDFCBANK", "ICICIBANK"), ("TCS", "INFY"), ("SBIN", "AXISBANK")):
                df_a = bars_snap.get(sym_a)
                df_b = bars_snap.get(sym_b)
                if df_a is None or df_b is None:
                    continue
                common = df_a.index.intersection(df_b.index)
                if len(common) < 35:
                    continue
                kp = evaluate_kalman_pair(
                    symbol_a=sym_a,
                    symbol_b=sym_b,
                    prices_a=df_a.loc[common, "close"].to_numpy(),
                    prices_b=df_b.loc[common, "close"].to_numpy(),
                    instrument_segment="NSE:EQ",
                )
                if kp.status == "ACTIVE":
                    candidates.append(
                        {
                            "alert_id": generate_alert_id(
                                f"{sym_a}_{sym_b}", "ALPHA_PAIRS_KALMAN", variant=kp.signal
                            ),
                            "sleeve": "PAIRS_KALMAN",
                            "symbol": f"{sym_a}/{sym_b}",
                            "exchange": "NSE",
                            "structure": kp.signal,
                            "vehicle": "NSE:EQ",
                            "edge_score": round(
                                min(0.95, 0.55 + abs(kp.innovation_zscore) * 0.1), 4
                            ),
                            "ltp": float(df_a["close"].iloc[-1]),
                            "rationale": f"Kalman z={kp.innovation_zscore:+.2f}, ADF p={kp.cointegration_pvalue:.3f}",
                            "execution_mode_scope": "SHADOW_ONLY",
                            "ts": ref_dt.isoformat(),
                        }
                    )

        if self._on_candidate_alert is not None:
            for cand in candidates:
                self._on_candidate_alert(cand)
        with self._lock:
            self._emitted_signals.extend(candidates)
        return candidates
