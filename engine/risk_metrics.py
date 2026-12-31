"""
engine/risk_metrics.py
──────────────────────
Portfolio risk metrics: Value-at-Risk (VaR), Conditional VaR (CVaR),
correlation matrix, and concentration analysis.

VaR: "With 95% confidence, you won't lose more than ₹X in one day."
CVaR: "If the worst 5% of days happen, your avg loss would be ₹X."

Usage:
    from engine.risk_metrics import compute_var, compute_portfolio_risk, print_risk_report

    # Single stock
    var = compute_var("RELIANCE", confidence=0.95, days=1)

    # Full portfolio
    report = compute_portfolio_risk()
    report.print_report()
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Optional

import numpy as np
import pandas as pd

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

console = Console()


@dataclass
class VaRResult:
    """Value-at-Risk calculation result for a single holding."""

    symbol: str
    position_value: float  # current market value
    var_95: float  # 1-day 95% VaR (INR)
    var_99: float  # 1-day 99% VaR (INR)
    cvar_95: float  # Conditional VaR at 95% (INR)
    volatility: float  # annualized volatility %
    daily_vol: float  # daily volatility %


@dataclass
class PortfolioRiskReport:
    """Comprehensive portfolio risk report."""

    # Portfolio-level VaR
    portfolio_value: float
    portfolio_var_95: float  # 1-day 95% VaR (INR)
    portfolio_var_99: float
    portfolio_cvar_95: float
    portfolio_volatility: float  # annualized %

    # Per-holding breakdown
    holding_vars: list[VaRResult] = field(default_factory=list)

    # Correlation
    correlation_matrix: Optional[dict] = None  # symbol → symbol → corr
    high_correlations: list[str] = field(default_factory=list)

    # Concentration
    top_concentration: list[dict] = field(default_factory=list)  # [{symbol, pct}]
    hhi: float = 0.0  # Herfindahl-Hirschman Index (0-1)
    concentration_risk: str = "LOW"  # LOW / MEDIUM / HIGH

    def print_report(self) -> None:
        """Display risk report as Rich panels + tables."""
        # Portfolio summary
        var_pct = self.portfolio_var_95 / self.portfolio_value * 100 if self.portfolio_value else 0
        lines = [
            f"  Portfolio Value    : {self.portfolio_value:,.0f}",
            f"  Annual Volatility  : {self.portfolio_volatility:.1f}%",
            "",
            "  [bold]Value-at-Risk (1-day)[/bold]",
            f"  VaR 95%  : [red]{self.portfolio_var_95:,.0f}[/red] ({var_pct:.2f}%)",
            f"  VaR 99%  : [red]{self.portfolio_var_99:,.0f}[/red]",
            f"  CVaR 95% : [red]{self.portfolio_cvar_95:,.0f}[/red]  (avg loss in worst 5% of days)",
            "",
            "  [bold]Concentration[/bold]",
            f"  HHI Index : {self.hhi:.3f}  ({self.concentration_risk})",
        ]

        console.print(
            Panel(
                "\n".join(lines),
                title="[bold cyan]Portfolio Risk Report[/bold cyan]",
                border_style="cyan",
            )
        )

        # Per-holding VaR
        if self.holding_vars:
            table = Table(title="Per-Holding VaR (1-day)", show_lines=False)
            table.add_column("Symbol", style="bold", width=14)
            table.add_column("Value", justify="right", width=12)
            table.add_column("Vol (ann)", justify="right", width=10)
            table.add_column("VaR 95%", justify="right", width=12)
            table.add_column("CVaR 95%", justify="right", width=12)

            for v in sorted(self.holding_vars, key=lambda x: -x.var_95):
                table.add_row(
                    v.symbol,
                    f"{v.position_value:,.0f}",
                    f"{v.volatility:.1f}%",
                    f"[red]{v.var_95:,.0f}[/red]",
                    f"[red]{v.cvar_95:,.0f}[/red]",
                )
            console.print(table)

        # High correlations
        if self.high_correlations:
            console.print("\n[bold yellow]High Correlations (>0.7):[/bold yellow]")
            for hc in self.high_correlations:
                console.print(f"  {hc}")

        # Concentration
        if self.top_concentration:
            console.print("\n[bold]Top Concentration:[/bold]")
            for c in self.top_concentration[:5]:
                console.print(f"  {c['symbol']:12s} {c['pct']:.1f}%")


# ── VaR Calculations ─────────────────────────────────────────


def compute_var(
    symbol: str,
    position_value: float = 100000,
    confidence: float = 0.95,
    days: int = 1,
    lookback_days: int = 252,
    returns: Optional[np.ndarray] = None,
) -> VaRResult:
    """
    Compute VaR for a single stock using historical simulation.

    Method: sort historical daily returns, VaR = percentile loss.
    """
    if returns is None:
        returns = _get_daily_returns(symbol, lookback_days)
    if returns is None or len(returns) < 30:
        # Fallback: assume 2% daily vol; true Gaussian 95% CVaR/VaR ratio = 1.2533 (phi(1.645)/(0.05*1.645))
        daily_vol = 0.02
        ann_vol = daily_vol * math.sqrt(252) * 100
        z_conf = 2.326 if confidence >= 0.99 else 1.645
        var_95 = position_value * daily_vol * 1.645 * math.sqrt(days)
        var_99 = position_value * daily_vol * 2.326 * math.sqrt(days)
        var_sel = position_value * daily_vol * z_conf * math.sqrt(days)
        return VaRResult(
            symbol=symbol,
            position_value=position_value,
            var_95=round(var_95, 2),
            var_99=round(var_99, 2),
            cvar_95=round(max(var_95 * 1.2533, var_sel * 1.0), 2),
            volatility=round(ann_vol, 1),
            daily_vol=round(daily_vol * 100, 2),
        )

    daily_vol = float(np.std(returns, ddof=1))
    ann_vol = daily_vol * math.sqrt(252)

    # Historical VaR (honoring confidence for primary tail threshold)
    sorted_returns = np.sort(returns)
    var_95_pct = float(np.percentile(sorted_returns, (1 - 0.95) * 100))
    var_99_pct = float(np.percentile(sorted_returns, (1 - 0.99) * 100))
    c_pct = max(0.005, min(0.25, 1.0 - float(confidence)))
    var_c_pct = float(np.percentile(sorted_returns, c_pct * 100))

    # Scale for multi-day
    var_95 = abs(var_95_pct) * position_value * math.sqrt(days)
    var_99 = abs(var_99_pct) * position_value * math.sqrt(days)

    # CVaR (Expected Shortfall): average of returns below requested VaR cutoff
    tail_returns = sorted_returns[sorted_returns <= var_c_pct]
    cvar_pct = float(np.mean(tail_returns)) if len(tail_returns) > 0 else var_c_pct
    cvar_95 = abs(cvar_pct) * position_value * math.sqrt(days)

    return VaRResult(
        symbol=symbol,
        position_value=position_value,
        var_95=round(var_95, 2),
        var_99=round(var_99, 2),
        cvar_95=round(cvar_95, 2),
        volatility=round(ann_vol * 100, 1),
        daily_vol=round(daily_vol * 100, 2),
    )


def compute_portfolio_risk() -> PortfolioRiskReport:
    """
    Compute portfolio-level risk metrics from current holdings.
    Uses correlation-adjusted VaR (not just sum of individual VaRs).
    """
    # Load holdings
    holdings = _get_holdings()
    if not holdings:
        return PortfolioRiskReport(
            portfolio_value=0,
            portfolio_var_95=0,
            portfolio_var_99=0,
            portfolio_cvar_95=0,
            portfolio_volatility=0,
        )

    symbols = [h["symbol"] for h in holdings]
    values = [h["value"] for h in holdings]
    total_value = sum(values)

    # Pre-load local EOD history once in batch before falling back to yfinance, and fetch returns ONCE per holding.
    eod_batch: dict[str, Any] = {}
    try:
        from engine.eod_store import get_cached_ohlcv_batch

        eod_batch = get_cached_ohlcv_batch(symbols, days=260) or {}
    except Exception:
        eod_batch = {}

    # Per-holding VaR & date-indexed returns (single pass per symbol)
    holding_vars = []
    all_returns_series: dict[str, pd.Series] = {}

    for h in holdings:
        sym = h["symbol"]
        ret_s = _get_daily_returns_series(sym, prefetched_df=eod_batch.get(sym))
        ret_arr = ret_s.to_numpy(dtype=float) if ret_s is not None else None
        var = compute_var(sym, h["value"], returns=ret_arr)
        holding_vars.append(var)
        if ret_s is not None and len(ret_s) >= 2:
            all_returns_series[sym] = ret_s

    # Date-aligned Correlation Matrix & Portfolio Returns (never tail-slice mismatched dates!)
    corr_matrix = {}
    high_corrs = []
    aligned_df = pd.DataFrame()

    if len(all_returns_series) >= 2:
        aligned_df = pd.concat(all_returns_series, axis=1, join="inner").dropna()
        if len(aligned_df) >= 20 and len(aligned_df.columns) >= 2:
            corr = aligned_df.corr()
            corr_matrix = corr.to_dict()
            syms = list(aligned_df.columns)
            for i in range(len(syms)):
                for j in range(i + 1, len(syms)):
                    c = float(corr.iloc[i, j])
                    if abs(c) > 0.7:
                        high_corrs.append(f"{syms[i]} ↔ {syms[j]}: {c:.2f}")

    # Portfolio VaR (date-aligned correlation-adjusted)
    if not aligned_df.empty and len(aligned_df.columns) >= 2 and total_value > 0:
        val_map = {h["symbol"]: float(h["value"]) for h in holdings}
        cols = list(aligned_df.columns)
        col_val_sum = sum(val_map.get(s, 0.0) for s in cols)
        if col_val_sum > 0 and len(cols) == len(symbols):
            weights = np.array([val_map.get(s, 0.0) / col_val_sum for s in cols], dtype=float)
            port_returns = aligned_df.to_numpy(dtype=float) @ weights
            port_vol = float(np.std(port_returns, ddof=1)) * math.sqrt(252)
            sorted_port = np.sort(port_returns)
            p_var_95_pct = float(np.percentile(sorted_port, 5))
            p_var_95 = abs(p_var_95_pct) * total_value
            p_var_99 = abs(float(np.percentile(sorted_port, 1))) * total_value
            tail = sorted_port[sorted_port <= p_var_95_pct]
            p_cvar = abs(float(np.mean(tail))) * total_value if len(tail) > 0 else p_var_95 * 1.2533
        else:
            p_var_95 = sum(v.var_95 for v in holding_vars)
            p_var_99 = sum(v.var_99 for v in holding_vars)
            p_cvar = sum(v.cvar_95 for v in holding_vars)
            port_vol = (
                sum(v.volatility * (values[i] / total_value) for i, v in enumerate(holding_vars))
                / 100.0
            )
    else:
        p_var_95 = sum(v.var_95 for v in holding_vars)
        p_var_99 = sum(v.var_99 for v in holding_vars)
        p_cvar = sum(v.cvar_95 for v in holding_vars)
        port_vol = (
            sum(v.volatility * (values[i] / total_value) for i, v in enumerate(holding_vars))
            / 100.0
            if (holding_vars and total_value > 0)
            else 0.0
        )

    # Concentration analysis
    top_conc = sorted(
        [{"symbol": h["symbol"], "pct": h["value"] / total_value * 100} for h in holdings],
        key=lambda x: -x["pct"],
    )

    # HHI (0 = perfectly diversified, 1 = single stock)
    hhi = sum((v / total_value) ** 2 for v in values) if total_value > 0 else 0
    conc_risk = "HIGH" if hhi > 0.25 else "MEDIUM" if hhi > 0.15 else "LOW"

    return PortfolioRiskReport(
        portfolio_value=round(total_value, 2),
        portfolio_var_95=round(p_var_95, 2),
        portfolio_var_99=round(p_var_99, 2),
        portfolio_cvar_95=round(p_cvar, 2),
        # port_vol is strictly decimal annualized vol — never skip *100 when >= 1.0 (100%+ vol)!
        portfolio_volatility=round(port_vol * 100.0, 1),
        holding_vars=holding_vars,
        correlation_matrix=corr_matrix or None,
        high_correlations=high_corrs,
        top_concentration=top_conc,
        hhi=round(hhi, 3),
        concentration_risk=conc_risk,
    )


# ── Helpers ──────────────────────────────────────────────────


def _get_daily_returns_series(
    symbol: str,
    days: int = 252,
    prefetched_df: Optional[Any] = None,
) -> Optional[pd.Series]:
    """Fetch date-indexed daily returns from local EOD store first, falling back to yfinance."""
    try:
        df_local = prefetched_df
        if df_local is None:
            try:
                from engine.eod_store import get_cached_ohlcv_batch

                df_local = (get_cached_ohlcv_batch([symbol], days=max(260, days + 10)) or {}).get(
                    symbol
                )
            except Exception:
                df_local = None
        if df_local is not None and len(df_local) >= 30:
            col_c = "close" if "close" in df_local.columns else "Close"
            if col_c in df_local.columns:
                cs = df_local[col_c].dropna().astype(float)
                cs = cs[cs > 0]
                if len(cs) >= 30:
                    rets = cs.pct_change().dropna()
                    if isinstance(rets.index, pd.DatetimeIndex):
                        from market.ohlcv_utils import ensure_tz_naive_index

                        rets = ensure_tz_naive_index(rets)
                        rets.index = rets.index.normalize()
                    return rets[~rets.index.duplicated(keep="last")]

        from market.ohlcv_utils import ensure_tz_naive_ts
        from market.yfinance_provider import yf_get_ohlcv

        data = yf_get_ohlcv(symbol, period="1y")
        if not data or len(data) < 30:
            return None
        pairs = [
            (
                ensure_tz_naive_ts(pd.Timestamp(d.get("date") or d.get("timestamp"))).normalize(),
                float(d["close"]),
            )
            for d in data
            if d.get("close") and float(d["close"]) > 0 and (d.get("date") or d.get("timestamp"))
        ]
        if len(pairs) >= 30:
            s = pd.Series([p[1] for p in pairs], index=[p[0] for p in pairs], dtype=float)
            s = s[~s.index.duplicated(keep="last")].sort_index()
            return s.pct_change().dropna()
        closes = np.array(
            [float(d["close"]) for d in data if d.get("close") and float(d["close"]) > 0]
        )
        if len(closes) < 30:
            return None
        return pd.Series(np.diff(closes) / closes[:-1], dtype=float)
    except Exception:
        return None


def _get_daily_returns(
    symbol: str,
    days: int = 252,
    prefetched_df: Optional[Any] = None,
) -> Optional[np.ndarray]:
    """Fetch daily returns array from local EOD store first, falling back to yfinance."""
    s = _get_daily_returns_series(symbol, days=days, prefetched_df=prefetched_df)
    return s.to_numpy(dtype=float) if s is not None else None


def _get_holdings() -> list[dict]:
    """Get current holdings from broker or return empty list."""
    try:
        from brokers.session import get_execution_broker

        broker = get_execution_broker()
        holdings = broker.get_holdings()
        return [
            {"symbol": h.symbol, "value": h.last_price * h.quantity, "qty": h.quantity}
            for h in holdings
            if h.quantity > 0
        ]
    except Exception:
        return []


def print_risk_report() -> None:
    """Display full portfolio risk report."""
    report = compute_portfolio_risk()
    report.print_report()
