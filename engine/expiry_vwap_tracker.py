"""engine/expiry_vwap_tracker.py — Indicative 15:00-15:30 IST Expiry Settlement VWAP Tracker.

Implements post-Dec 7, 2026 SEBI Closing Auction Session (CAS) & expiry settlement mechanics:
  - Expiring index & stock F&O settle on the 30-minute continuous cash VWAP (15:00-15:30 IST),
    NOT the 15:40 CAS equilibrium close.
  - Each elapsed minute in [15:00, 15:30] locks in a growing fraction of the final settlement
    price; for arithmetic time-average VWAP settlement under Brownian motion, remaining effective
    variance scales proportionally to (T_rem / 30)^3 (weight squared times remaining duration).
  - Non-expiring index/stock derivatives continue trading until 15:45 IST, creating a measurable
    dispersion basis against the 15:30 expiry VWAP and 15:40 CAS auction close.

Fail-closed honesty: returns status="UNAVAILABLE" with None fields whenever spot or rolling
VWAP observations are absent. Never fabricates settlement estimates.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Optional, Sequence

from config.constants import IST
from market.rule_schedule import (
    closing_vwap_window,
    is_cas_derivative_dispersion_window,
    is_cas_full_window,
    is_cas_order_transition_active,
)


@dataclass(frozen=True)
class ExpiryVWAPSnapshot:
    underlying: str
    status: str  # ACTIVE | OUTSIDE_WINDOW | UNAVAILABLE
    as_of_ist: str
    is_expiry: bool
    live_spot: Optional[float]
    indicative_30m_vwap: Optional[float]
    spot_minus_vwap_pts: Optional[float]
    spot_minus_vwap_bps: Optional[float]
    locked_fraction: float
    remaining_minutes: float
    effective_variance_scale: float
    cas_window_active: bool
    cas_dispersion_active: bool
    cas_phase2_iceberg_carryover: bool
    sample_count: int
    provenance: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_indicative_expiry_vwap(
    underlying: str,
    samples: Sequence[tuple[float, float]] | None = None,
    *,
    live_spot: Optional[float] = None,
    as_of_dt: Optional[datetime] = None,
    is_expiry: bool = True,
    provenance: str = "REAL/LIVE",
) -> ExpiryVWAPSnapshot:
    """Compute indicative 15:00-15:30 IST expiry settlement VWAP from (price, weight/volume) samples.

    If ``samples`` carry zero/equal volume (e.g., index spot prints), falls back strictly to
    equal-weighted time-average (TWAP) and tags provenance as ``TWAP_INDEX_PROXY`` explicitly.
    """
    ref = as_of_dt or datetime.now(IST)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=IST)
    else:
        ref = ref.astimezone(IST)

    clean = str(underlying or "").upper().strip()
    in_vwap_win = closing_vwap_window(ref, is_expiry=is_expiry)
    cas_active = is_cas_full_window(ref)
    disp_active = is_cas_derivative_dispersion_window(ref)
    phase2_active = is_cas_order_transition_active(ref.date())

    t = ref.time()
    start_sec = 15 * 3600
    end_sec = 15 * 3600 + 30 * 60
    cur_sec = t.hour * 3600 + t.minute * 60 + t.second

    if not is_expiry:
        locked_frac = 0.0
        rem_mins = 30.0
    elif cur_sec <= start_sec:
        locked_frac = 0.0
        rem_mins = 30.0
    elif cur_sec >= end_sec:
        locked_frac = 1.0
        rem_mins = 0.0
    else:
        locked_frac = round((cur_sec - start_sec) / 1800.0, 4)
        rem_mins = round((end_sec - cur_sec) / 60.0, 2)

    # Arithmetic 30m VWAP settlement under Brownian motion:
    # remaining variance = ((T_rem / 30)^2) * (T_rem / 30) = (T_rem / 30)^3.
    eff_var_scale = round((rem_mins / 30.0) ** 3, 4)

    spot_val = float(live_spot) if (live_spot is not None and float(live_spot) > 0) else None
    valid_pairs = [
        (float(p), float(w))
        for p, w in (samples or [])
        if p is not None and float(p) > 0 and w is not None and float(w) >= 0
    ]

    if not in_vwap_win and cur_sec < end_sec:
        return ExpiryVWAPSnapshot(
            underlying=clean,
            status="OUTSIDE_WINDOW",
            as_of_ist=ref.strftime("%Y-%m-%d %H:%M:%S IST"),
            is_expiry=is_expiry,
            live_spot=spot_val,
            indicative_30m_vwap=None,
            spot_minus_vwap_pts=None,
            spot_minus_vwap_bps=None,
            locked_fraction=locked_frac,
            remaining_minutes=rem_mins,
            effective_variance_scale=eff_var_scale,
            cas_window_active=cas_active,
            cas_dispersion_active=disp_active,
            cas_phase2_iceberg_carryover=phase2_active,
            sample_count=len(valid_pairs),
            provenance=provenance,
        )

    if not valid_pairs:
        return ExpiryVWAPSnapshot(
            underlying=clean,
            status="UNAVAILABLE",
            as_of_ist=ref.strftime("%Y-%m-%d %H:%M:%S IST"),
            is_expiry=is_expiry,
            live_spot=spot_val,
            indicative_30m_vwap=None,
            spot_minus_vwap_pts=None,
            spot_minus_vwap_bps=None,
            locked_fraction=locked_frac,
            remaining_minutes=rem_mins,
            effective_variance_scale=eff_var_scale,
            cas_window_active=cas_active,
            cas_dispersion_active=disp_active,
            cas_phase2_iceberg_carryover=phase2_active,
            sample_count=0,
            provenance="UNAVAILABLE",
        )

    total_w = sum(w for _, w in valid_pairs)
    if total_w > 0:
        ind_vwap = sum(p * w for p, w in valid_pairs) / total_w
        eff_prov = provenance
    else:
        ind_vwap = sum(p for p, _ in valid_pairs) / len(valid_pairs)
        eff_prov = "TWAP_INDEX_PROXY"

    ind_vwap = round(ind_vwap, 2)
    diff_pts = round(spot_val - ind_vwap, 2) if spot_val is not None else None
    diff_bps = (
        round(((spot_val - ind_vwap) / ind_vwap) * 10000.0, 2)
        if (spot_val is not None and ind_vwap > 0)
        else None
    )

    return ExpiryVWAPSnapshot(
        underlying=clean,
        status="ACTIVE" if closing_vwap_window(ref, is_expiry=True) else "SETTLED_WINDOW",
        as_of_ist=ref.strftime("%Y-%m-%d %H:%M:%S IST"),
        is_expiry=is_expiry,
        live_spot=spot_val,
        indicative_30m_vwap=ind_vwap,
        spot_minus_vwap_pts=diff_pts,
        spot_minus_vwap_bps=diff_bps,
        locked_fraction=locked_frac,
        remaining_minutes=rem_mins,
        effective_variance_scale=eff_var_scale,
        cas_window_active=cas_active,
        cas_dispersion_active=disp_active,
        cas_phase2_iceberg_carryover=phase2_active,
        sample_count=len(valid_pairs),
        provenance=eff_prov,
    )
