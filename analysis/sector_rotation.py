"""
analysis/sector_rotation.py
───────────────────────────
Relative Rotation Graph (RRG) & Sector Momentum analysis for NSE sectors.

Computes JdK RS-Ratio (trend) and JdK RS-Momentum (velocity) for all major
Indian sector indices relative to the benchmark (NIFTY 50).

Classifies sectors into 4 institutional quadrants:
  - LEADING   (RS-Ratio >= 100, RS-Momentum >= 100): Outperforming with positive momentum.
  - WEAKENING (RS-Ratio >= 100, RS-Momentum < 100):  Outperforming, but losing momentum.
  - LAGGING   (RS-Ratio < 100,  RS-Momentum < 100):  Underperforming with negative momentum.
  - IMPROVING (RS-Ratio < 100,  RS-Momentum >= 100): Underperforming, but gaining momentum.

Includes stock-to-sector mapping and sector tailwind alignment scoring.
"""

from __future__ import annotations

import concurrent.futures
import logging
import threading
import time

logger = logging.getLogger("analysis.sector_rotation")

_RRG_STALE_LOCK = threading.Lock()
_RRG_STALE_CACHE: tuple[float, list[Any]] = (0.0, [])
_RRG_BG_INFLIGHT = False


from dataclasses import dataclass
from typing import Any, Optional


@dataclass
class SectorRRGPoint:
    """A single sector's coordinates on the Relative Rotation Graph."""

    sector: str
    symbol: str  # Index ticker (e.g. ^CNXIT)
    rs_ratio: float  # >100 = outperforming benchmark trend
    rs_momentum: float  # >100 = accelerating relative momentum
    quadrant: str  # "LEADING" | "WEAKENING" | "LAGGING" | "IMPROVING"
    day_change_pct: float = 0.0
    benchmark_change_pct: float = 0.0
    relative_strength: float = 100.0  # Normalized RS (0-200)
    trail: Optional[list[dict[str, float]]] = None  # Historical 4-period rotation trail
    top_stocks: Optional[list[str]] = None  # Key constituent stocks
    factor_drivers: Optional[list[str]] = None  # Key macroeconomic / factor drivers

    def as_dict(self) -> dict[str, Any]:
        return {
            "sector": self.sector,
            "symbol": self.symbol,
            "rs_ratio": round(self.rs_ratio, 2),
            "rs_momentum": round(self.rs_momentum, 2),
            "quadrant": self.quadrant,
            "day_change_pct": round(self.day_change_pct, 2),
            "benchmark_change_pct": round(self.benchmark_change_pct, 2),
            "relative_strength": round(self.relative_strength, 2),
            "trail": self.trail or [],
            "top_stocks": self.top_stocks or [],
            "factor_drivers": self.factor_drivers or [],
        }


# ── NSE Sector Definitions ─────────────────────────────────────

NSE_SECTORS: dict[str, str] = {
    "BANK": "^NSEBANK",
    "CAPITAL_MARKETS": "^CNXFIN",
    "FIN_SERV": "^CNXFIN",
    "IT": "^CNXIT",
    "FINTECH": "^CNXIT",
    "PHARMA": "^CNXPHARMA",
    "AUTO": "^CNXAUTO",
    "FMCG": "^CNXFMCG",
    "METAL": "^CNXMETAL",
    "REALTY": "^CNXREALTY",
    "ENERGY": "^CNXENERGY",
    "INFRA": "^CNXINFRA",
    "PSU_BANK": "^CNXPSUBANK",
    "BROAD_MARKET": "^CRSLDX",
}

BENCHMARK_TICKER = "^NSEI"  # NIFTY 50

# ── Stock to Sector Mapping ───────────────────────────────────

STOCK_SECTOR_MAP: dict[str, str] = {
    # IT & Software / Technology / EMS
    "INFY": "IT",
    "TCS": "IT",
    "WIPRO": "IT",
    "HCLTECH": "IT",
    "TECHM": "IT",
    "LTIM": "IT",
    "COFORGE": "IT",
    "PERSISTENT": "IT",
    "MPHASIS": "IT",
    "OFSS": "IT",
    "KPITTECH": "IT",
    "TATAELXSI": "IT",
    "CYIENT": "IT",
    "NAUKRI": "IT",
    "MAPMYINDIA": "IT",
    "DIXON": "IT",
    "AFFLE": "IT",
    "BSOFT": "IT",
    "HAPPSTMNDS": "IT",
    "INTELLECT": "IT",
    "JUSTDIAL": "IT",
    "LATENTVIEW": "IT",
    "LTTS": "IT",
    "MASTEK": "IT",
    "NEWGEN": "IT",
    "RATEGAIN": "IT",
    "ROUTE": "IT",
    "SONATSOFTW": "IT",
    "TANLA": "IT",
    "ZENSARTECH": "IT",
    "KAYNES": "IT",
    "SYRMA": "IT",
    "SAGILITY": "IT",
    "PGEL": "IT",
    # Fintech & Consumer Internet Platforms
    "POLICYBZR": "FINTECH",
    "PAYTM": "FINTECH",
    "ETERNAL": "FINTECH",
    "SWIGGY": "FINTECH",
    "NYKAA": "FINTECH",
    "CARTRADE": "FINTECH",
    # Private Banks
    "HDFCBANK": "BANK",
    "ICICIBANK": "BANK",
    "KOTAKBANK": "BANK",
    "AXISBANK": "BANK",
    "INDUSINDBK": "BANK",
    "FEDERALBNK": "BANK",
    "BANDHANBNK": "BANK",
    "AUBANK": "BANK",
    "IDFCFIRSTB": "BANK",
    "RBLBANK": "BANK",
    "YESBANK": "BANK",
    "UJJIVANSFB": "BANK",
    # Financial Services, NBFCs & Insurance
    "BAJFINANCE": "FIN_SERV",
    "BAJAJFINSV": "FIN_SERV",
    "BAJAJHLDNG": "FIN_SERV",
    "CHOLAFIN": "FIN_SERV",
    "MUTHOOTFIN": "FIN_SERV",
    "SHRIRAMFIN": "FIN_SERV",
    "JIOFIN": "FIN_SERV",
    "ABCAPITAL": "FIN_SERV",
    "LTF": "FIN_SERV",
    "LICHSGFIN": "FIN_SERV",
    "MANAPPURAM": "FIN_SERV",
    "PNBHOUSING": "FIN_SERV",
    "SBICARD": "FIN_SERV",
    "PFC": "FIN_SERV",
    "RECLTD": "FIN_SERV",
    "IREDA": "FIN_SERV",
    "HUDCO": "FIN_SERV",
    "HDFCLIFE": "FIN_SERV",
    "SBILIFE": "FIN_SERV",
    "ICICIGI": "FIN_SERV",
    "ICICIPRULI": "FIN_SERV",
    "LICI": "FIN_SERV",
    "MFSL": "FIN_SERV",
    "NIACL": "FIN_SERV",
    "GICRE": "FIN_SERV",
    "STARHEALTH": "FIN_SERV",
    # Capital Markets, Exchanges, Depositories & AMCs
    "BSE": "CAPITAL_MARKETS",
    "MCX": "CAPITAL_MARKETS",
    "CDSL": "CAPITAL_MARKETS",
    "KFINTECH": "CAPITAL_MARKETS",
    "ANANDRATHI": "CAPITAL_MARKETS",
    "ANGELONE": "CAPITAL_MARKETS",
    "360ONE": "CAPITAL_MARKETS",
    "MOTILALOFS": "CAPITAL_MARKETS",
    "CAMS": "CAPITAL_MARKETS",
    "HDFCAMC": "CAPITAL_MARKETS",
    "IEX": "CAPITAL_MARKETS",
    "UTIAMC": "CAPITAL_MARKETS",
    "NAM-INDIA": "CAPITAL_MARKETS",
    "NUVAMA": "CAPITAL_MARKETS",
    "ABSLAMC": "CAPITAL_MARKETS",
    "PRUDENT": "CAPITAL_MARKETS",
    # PSU Banks
    "SBIN": "PSU_BANK",
    "BANKBARODA": "PSU_BANK",
    "CANBK": "PSU_BANK",
    "PNB": "PSU_BANK",
    "UNIONBANK": "PSU_BANK",
    "INDIANB": "PSU_BANK",
    "BANKINDIA": "PSU_BANK",
    "MAHABANK": "PSU_BANK",
    "IOB": "PSU_BANK",
    "CENTRALBK": "PSU_BANK",
    "UCOBANK": "PSU_BANK",
    "PSB": "PSU_BANK",
    # Pharma & Healthcare
    "SUNPHARMA": "PHARMA",
    "DRREDDY": "PHARMA",
    "CIPLA": "PHARMA",
    "DIVISLAB": "PHARMA",
    "APOLLOHOSP": "PHARMA",
    "LUPIN": "PHARMA",
    "TORNTPHARM": "PHARMA",
    "ZYDUSLIFE": "PHARMA",
    "MANKIND": "PHARMA",
    "MAXHEALTH": "PHARMA",
    "FORTIS": "PHARMA",
    "MEDANTA": "PHARMA",
    "LALPATHLAB": "PHARMA",
    "SYNGENE": "PHARMA",
    "GLENMARK": "PHARMA",
    "BIOCON": "PHARMA",
    "AUROPHARMA": "PHARMA",
    "IPCALAB": "PHARMA",
    "AARTIDRUGS": "PHARMA",
    "ABBOTINDIA": "PHARMA",
    "AJANTPHARM": "PHARMA",
    "ALKEM": "PHARMA",
    "ASTRAZEN": "PHARMA",
    "BLISSGVS": "PHARMA",
    "CAPLIPHARM": "PHARMA",
    "ERIS": "PHARMA",
    "FDC": "PHARMA",
    "GLAXO": "PHARMA",
    "GRANULES": "PHARMA",
    "JBCHEPHARM": "PHARMA",
    "KIMS": "PHARMA",
    "LAURUSLABS": "PHARMA",
    "MARKSANS": "PHARMA",
    "NATCOPHARM": "PHARMA",
    "NEULANDLAB": "PHARMA",
    "PFIZER": "PHARMA",
    "POLYMED": "PHARMA",
    "RAINBOW": "PHARMA",
    "RPGPHILIFE": "PHARMA",
    "SANOFI": "PHARMA",
    "SEQUENT": "PHARMA",
    "STAR": "PHARMA",
    "SUVENPHAR": "PHARMA",
    "THYROCARE": "PHARMA",
    "VIJAYA": "PHARMA",
    "YATHARTH": "PHARMA",
    # Auto & Mobility
    "TATAMOTORS": "AUTO",
    "MARUTI": "AUTO",
    "M&M": "AUTO",
    "BAJAJ-AUTO": "AUTO",
    "HEROMOTOCO": "AUTO",
    "EICHERMOT": "AUTO",
    "TVSMOTOR": "AUTO",
    "BHARATFORG": "AUTO",
    "MOTHERSON": "AUTO",
    "ASHOKLEY": "AUTO",
    "SONACOMS": "AUTO",
    "UNOMINDA": "AUTO",
    "EXIDEIND": "AUTO",
    "MRF": "AUTO",
    "APOLLOTYRE": "AUTO",
    "BALKRISIND": "AUTO",
    "BOSCHLTD": "AUTO",
    "LANDMARK": "AUTO",
    # FMCG, Retail & Consumption
    "ITC": "FMCG",
    "HINDUNILVR": "FMCG",
    "NESTLEIND": "FMCG",
    "BRITANNIA": "FMCG",
    "TATACONSUM": "FMCG",
    "DABUR": "FMCG",
    "MARICO": "FMCG",
    "GODREJCP": "FMCG",
    "COLPAL": "FMCG",
    "VARUN": "FMCG",
    "VBL": "FMCG",
    "TRENT": "FMCG",
    "DMART": "FMCG",
    "TITAN": "FMCG",
    "JUBLFOOD": "FMCG",
    "DEVYANI": "FMCG",
    "METRO": "FMCG",
    "PAGEIND": "FMCG",
    "BATAINDIA": "FMCG",
    "RADICO": "FMCG",
    "ASIANPAINT": "FMCG",
    "CAMPUS": "FMCG",
    "CARYSIL": "FMCG",
    "DREAMFOLKS": "FMCG",
    "ETHOSLTD": "FMCG",
    "MANYAVAR": "FMCG",
    "SAPPHIRE": "FMCG",
    "WESTLIFE": "FMCG",
    "AVANTIFEED": "FMCG",
    # Metals, Mining & Pipes
    "TATASTEEL": "METAL",
    "JSWSTEEL": "METAL",
    "HINDALCO": "METAL",
    "JINDALSTEL": "METAL",
    "NMDC": "METAL",
    "SAIL": "METAL",
    "VEDL": "METAL",
    "NATIONALUM": "METAL",
    "HINDZINC": "METAL",
    "APLLTD": "PHARMA",
    "RATNAMANI": "METAL",
    "JINDALSAW": "METAL",
    "GALLANTT": "METAL",
    "GRAVITA": "METAL",
    "HINDCOPPER": "METAL",
    "RAMASTEEL": "METAL",
    "SARDAEN": "METAL",
    "SHYAMMETL": "METAL",
    "WELCORP": "METAL",
    # Real Estate & Housing
    "DLF": "REALTY",
    "GODREJPROP": "REALTY",
    "OBEROIRLTY": "REALTY",
    "PRESTIGE": "REALTY",
    "PHOENIXLTD": "REALTY",
    "BRIGADE": "REALTY",
    "SOBHA": "REALTY",
    "ABREL": "REALTY",
    # Energy, Power & Renewables
    "RELIANCE": "ENERGY",
    "ONGC": "ENERGY",
    "NTPC": "ENERGY",
    "POWERGRID": "ENERGY",
    "COALINDIA": "ENERGY",
    "BPCL": "ENERGY",
    "IOC": "ENERGY",
    "GAIL": "ENERGY",
    "ADANIGREEN": "ENERGY",
    "ADANIPOWER": "ENERGY",
    "TATAPOWER": "ENERGY",
    "OIL": "ENERGY",
    "SUZLON": "ENERGY",
    "INOXWIND": "ENERGY",
    "NHPC": "ENERGY",
    "SJVN": "ENERGY",
    "TORNTPOWER": "ENERGY",
    "PREMIERENE": "ENERGY",
    "WAAREEENER": "ENERGY",
    "SWANCORP": "ENERGY",
    "GUJENERGY": "ENERGY",
    # Railways, Metros & Wagons (Mapped to INFRA parent index)
    "TITAGARH": "INFRA",
    "TEXRAIL": "INFRA",
    "JWL": "INFRA",
    "RVNL": "INFRA",
    "IRFC": "INFRA",
    "IRCON": "INFRA",
    "RITES": "INFRA",
    "RAILTEL": "INFRA",
    "BEML": "INFRA",
    # Defence & Aerospace (Mapped to INFRA parent index)
    "HAL": "INFRA",
    "BEL": "INFRA",
    "MAZDOCK": "INFRA",
    "COCHINSHIP": "INFRA",
    "GRSE": "INFRA",
    "BDL": "INFRA",
    "DATAPATTNS": "INFRA",
    "ZENTEC": "INFRA",
    "SOLARINDS": "INFRA",
    "MTARTECH": "INFRA",
    "PARAS": "INFRA",
    "ASTRA": "INFRA",
    "CYIENTDLM": "INFRA",
    # Infrastructure, Capital Goods, EPC, Building Materials
    "LT": "INFRA",
    "ADANIENT": "INFRA",
    "ADANIPORTS": "INFRA",
    "ULTRACEMCO": "INFRA",
    "GRASIM": "INFRA",
    "AMBUJACEM": "INFRA",
    "CONCOR": "INFRA",
    "GMRAIRPORT": "INFRA",
    "BHEL": "INFRA",
    "SIEMENS": "INFRA",
    "ABB": "INFRA",
    "POLYCAB": "INFRA",
    "KEI": "INFRA",
    "RRKABEL": "INFRA",
    "CGPOWER": "INFRA",
    "THERMAX": "INFRA",
    "KNRCON": "INFRA",
    "PNCINFRA": "INFRA",
    "NCC": "INFRA",
    "VOLTAS": "INFRA",
    "HAVELLS": "INFRA",
    "ASTRAL": "INFRA",
    "APLAPOLLO": "INFRA",
    "APOLLOPIPE": "INFRA",
    "FINPIPE": "INFRA",
    "PRINCEPIPE": "INFRA",
    "SUPREMEIND": "INFRA",
    "AIAENG": "INFRA",
    "CUMMINSIND": "INFRA",
    "ELECON": "INFRA",
    "ELECTCAST": "INFRA",
    "ENGINERSIN": "INFRA",
    "GEPIL": "INFRA",
    "POWERINDIA": "INFRA",
    "HONAUT": "INFRA",
    "ISGEC": "INFRA",
    "KPIL": "INFRA",
    "KIRLOSBROS": "INFRA",
    "KEC": "INFRA",
    "KIRLOSENG": "INFRA",
    "PRAJIND": "INFRA",
    "SCHAEFFLER": "INFRA",
    "SCHNEIDER": "INFRA",
    "SKFINDIA": "INFRA",
    "TDPOWERSYS": "INFRA",
    "TECHNOE": "INFRA",
    "TIMKEN": "INFRA",
    "TRITURBINE": "INFRA",
    "VOLTAMP": "INFRA",
    "RESPONIND": "INFRA",
    "GESHIP": "INFRA",
    "SCI": "INFRA",
    "GVT&D": "INFRA",
    "ENRIN": "INFRA",
    "AMBER": "FMCG",
    # Telecom & Logistics
    "BHARTIARTL": "INFRA",
    "DELHIVERY": "INFRA",
    "BLUEDART": "INFRA",
    "PVRINOX": "FMCG",
    "SUNTV": "FMCG",
    "ZEEL": "FMCG",
    "INDIGO": "INFRA",
    "TATACOMM": "INFRA",
    # Specialty Chemicals & Agrochemicals
    "PIIND": "PHARMA",
    "SRF": "PHARMA",
    "NAVINFLUOR": "PHARMA",
    "DEEPAKNTR": "PHARMA",
    "ATUL": "PHARMA",
    "COROMANDEL": "PHARMA",
    "UPL": "PHARMA",
    "TATACHEM": "PHARMA",
    "FLUOROCHEM": "PHARMA",
    "AETHER": "PHARMA",
    "FINEORG": "PHARMA",
    "CHAMBLFERT": "PHARMA",
    "DEEPAKFERT": "PHARMA",
    "DHANUKA": "PHARMA",
    "FACT": "PHARMA",
    "GNFC": "PHARMA",
    "GSFC": "PHARMA",
    "HIKAL": "PHARMA",
    "NFL": "PHARMA",
    "RCF": "PHARMA",
    "SHARDACROP": "PHARMA",
    "SUMICHEM": "PHARMA",
    "TATVA": "PHARMA",
}


# ── Sector Constituents & Macro Drivers Map ──────────────────

SECTOR_CONSTITUENTS: dict[str, list[str]] = {
    "IT": ["INFY", "TCS", "COFORGE", "PERSISTENT", "HCLTECH", "DIXON"],
    "FINTECH": ["POLICYBZR", "PAYTM", "ETERNAL", "SWIGGY", "NYKAA"],
    "BANK": ["HDFCBANK", "ICICIBANK", "KOTAKBANK", "AXISBANK"],
    "CAPITAL_MARKETS": ["BSE", "MCX", "CDSL", "KFINTECH", "ANANDRATHI", "ANGELONE", "360ONE"],
    "FIN_SERV": ["BAJFINANCE", "HDFCLIFE", "SBILIFE", "ICICIGI", "SHRIRAMFIN", "CHOLAFIN"],
    "PSU_BANK": ["SBIN", "BANKBARODA", "PNB", "CANBK"],
    "AUTO": ["M&M", "TATAMOTORS", "BAJAJ-AUTO", "MARUTI", "HEROMOTOCO"],
    "PHARMA": ["SUNPHARMA", "CIPLA", "DRREDDY", "DIVISLAB", "LUPIN"],
    "FMCG": ["ITC", "HINDUNILVR", "VBL", "NESTLEIND", "BRITANNIA", "TRENT"],
    "METAL": ["TATASTEEL", "JSWSTEEL", "HINDALCO", "JINDALSTEL"],
    "REALTY": ["DLF", "GODREJPROP", "OBEROIRLTY", "PRESTIGE"],
    "ENERGY": ["RELIANCE", "NTPC", "ONGC", "POWERGRID", "COALINDIA", "SUZLON"],
    "INFRA": ["LT", "HAL", "BEL", "TITAGARH", "SIEMENS", "ULTRACEMCO", "RVNL", "POWERINDIA", "ABB"],
    "BROAD_MARKET": ["RELIANCE", "TCS", "HDFCBANK", "INFY", "BHARTIARTL"],
}

SECTOR_DRIVERS: dict[str, list[str]] = {
    "IT": ["US Tech Demand", "Fed Rate Policy", "Cloud / Enterprise AI Migration"],
    "FINTECH": ["Digital Penetration", "Unit Economics & Take-Rates", "Platform ARPU Growth"],
    "BANK": ["Credit Growth (>14% YoY)", "NIM Normalization", "FII Sector Allocation"],
    "CAPITAL_MARKETS": ["Derivative Turnover & Retail SIPs", "MCX/BSE Volumes", "Wealth AUM Flows"],
    "FIN_SERV": ["NBFC Cost of Funds", "VNB Insurance Margins", "Credit Cycle Expansion"],
    "PSU_BANK": ["NPA Cleanups", "High RoA (>1.1%)", "Capex Disbursals"],
    "AUTO": ["Festive Channel Filling", "PV & 2W Volume Rebound", "EV Fleet Expansion"],
    "PHARMA": [
        "US Generics Pricing Stability",
        "Domestic Formulation Outperformance",
        "Biotech R&D",
    ],
    "FMCG": ["Rural Demand Recovery", "Raw Material Margin Expansion", "Volume Growth"],
    "METAL": [
        "Global Commodity Pricing",
        "China Stimulus Expectations",
        "Domestic Infra Consumption",
    ],
    "REALTY": [
        "Residential Pre-Sales Velocity",
        "Commercial Office Absorption",
        "Inventory Contraction",
    ],
    "ENERGY": ["Refining GRM Spreads", "Power Transmission Capex", "Renewable Energy Capacity"],
    "INFRA": ["National Rail / Highway Orders", "Defence Indigenisation", "Private Capex Cycle"],
    "BROAD_MARKET": ["Broad Market Liquidity", "Mutual Fund SIP Flows", "Macro Breadth"],
}

SECTOR_PROXY_STOCKS: dict[str, str] = {
    "IT": "INFY",
    "FINTECH": "POLICYBZR",
    "BANK": "HDFCBANK",
    "CAPITAL_MARKETS": "BSE",
    "FIN_SERV": "HDFCLIFE",
    "PSU_BANK": "SBIN",
    "AUTO": "M&M",
    "PHARMA": "SUNPHARMA",
    "FMCG": "ITC",
    "METAL": "TATASTEEL",
    "REALTY": "DLF",
    "ENERGY": "RELIANCE",
    "INFRA": "LT",
    "BROAD_MARKET": "RELIANCE",
}


def _sync_stock_sector_map_from_universe() -> None:
    """Hydrate missing canonical symbols in STOCK_SECTOR_MAP from analysis.universe SSOT."""
    try:
        from analysis.universe import _STOCK_TO_SECTOR

        psu_syms = {
            "SBIN",
            "BANKBARODA",
            "CANBK",
            "PNB",
            "UNIONBANK",
            "INDIANB",
            "BANKINDIA",
            "MAHABANK",
            "IOB",
            "CENTRALBK",
            "UCOBANK",
            "PSB",
        }
        fin_serv_syms = {
            "BAJFINANCE",
            "BAJAJFINSV",
            "BAJAJHLDNG",
            "CHOLAFIN",
            "MUTHOOTFIN",
            "SHRIRAMFIN",
            "JIOFIN",
            "ABCAPITAL",
            "LTF",
            "LICHSGFIN",
            "MANAPPURAM",
            "PNBHOUSING",
            "SBICARD",
            "PFC",
            "RECLTD",
            "IREDA",
            "HUDCO",
        }
        disallowed = {
            "INFOSYS",
            "ZOMATO",
            "CENTURYTEX",
            "UNOINDA",
            "CEINFO",
            "SWANENERGY",
            "JUPITERWAG",
            "KALPATPOWR",
            "HITACHI",
            "GSHIP",
            "KBL",
        }
        taxonomy_to_rrg = {
            "capital_markets": "CAPITAL_MARKETS",
            "insurance": "FIN_SERV",
            "fintech_internet": "FINTECH",
            "it": "IT",
            "auto": "AUTO",
            "defence": "INFRA",
            "energy": "ENERGY",
            "metals": "METAL",
            "pharma": "PHARMA",
            "fmcg": "FMCG",
            "realty": "REALTY",
            "infra": "INFRA",
            "chemicals": "PHARMA",
            "telecom": "INFRA",
            "railways": "INFRA",
            "commodity": "METAL",
            "currency": "BROAD_MARKET",
            "etf": "BROAD_MARKET",
            "crypto": "BROAD_MARKET",
            "index": "BROAD_MARKET",
            "broad_market": "BROAD_MARKET",
        }
        for sym, (sec_id, _) in _STOCK_TO_SECTOR.items():
            if not sym or sym in disallowed or sym in STOCK_SECTOR_MAP:
                continue
            if sec_id == "banking":
                mapped = (
                    "PSU_BANK"
                    if sym in psu_syms
                    else ("FIN_SERV" if sym in fin_serv_syms else "BANK")
                )
            else:
                mapped = taxonomy_to_rrg.get(sec_id, "BROAD_MARKET")
            if mapped != "BROAD_MARKET":
                STOCK_SECTOR_MAP[sym] = mapped
    except Exception as exc:
        logger.debug("[analysis.sector_rotation] Universe sync skipped: %s", exc)


_sync_stock_sector_map_from_universe()


def _classify_quadrant(rs_ratio: float, rs_momentum: float) -> str:
    """Classify into RRG quadrant."""
    if rs_ratio >= 100.0 and rs_momentum >= 100.0:
        return "LEADING"
    elif rs_ratio >= 100.0 and rs_momentum < 100.0:
        return "WEAKENING"
    elif rs_ratio < 100.0 and rs_momentum < 100.0:
        return "LAGGING"
    else:
        return "IMPROVING"


def compute_rrg_point_at(
    sec_closes: list[float], bm_closes: list[float], period: int = 14
) -> tuple[float, float]:
    """Compute single (rs_ratio, rs_momentum) point for a slice of closing prices."""
    if len(sec_closes) < period or len(bm_closes) < period:
        return 100.0, 100.0

    n = min(len(sec_closes), len(bm_closes))
    sec = sec_closes[-n:]
    bm = bm_closes[-n:]

    rs_series = [(s / b) * 100.0 if b > 0 else 100.0 for s, b in zip(sec, bm)]
    sub_rs = rs_series[-period:]
    mean_rs = sum(sub_rs) / len(sub_rs) if sub_rs else 100.0
    current_rs = rs_series[-1]

    if mean_rs > 0:
        ratio = 100.0 + ((current_rs - mean_rs) / mean_rs) * 100.0 * 2.5
    else:
        ratio = 100.0

    if len(rs_series) >= 4:
        past_rs = rs_series[-4]
        sub_past = rs_series[-period - 4 : -4] if len(rs_series) >= period + 4 else sub_rs
        past_mean = sum(sub_past) / len(sub_past) if sub_past else mean_rs
        past_ratio = (
            100.0 + ((past_rs - past_mean) / past_mean) * 100.0 * 2.5 if past_mean > 0 else 100.0
        )
        diff = ratio - past_ratio
        momentum = 100.0 + diff * 1.8
    else:
        momentum = 100.0

    return round(max(75.0, min(125.0, ratio)), 2), round(max(75.0, min(125.0, momentum)), 2)


def compute_rrg_series(
    sector_closes: list[float], benchmark_closes: list[float], period: int = 14
) -> tuple[float, float]:
    """
    Compute current JdK RS-Ratio and RS-Momentum from price history series.
    """
    return compute_rrg_point_at(sector_closes, benchmark_closes, period=period)


def get_sector_rrg_matrix(
    use_cache: bool = True,
    *,
    non_blocking: bool = False,
) -> list[SectorRRGPoint]:
    """
    Compute RRG coordinates and 4-period rotation trails for all major NSE sectors
    with 15-minute persistent caching and optional non-blocking SWR background refresh.
    """
    global _RRG_STALE_CACHE, _RRG_BG_INFLIGHT
    cache_key = "sector_rrg_matrix"
    if use_cache:
        try:
            from engine.analysis_cache import analysis_cache

            cached = analysis_cache.get_macro(cache_key)
            if cached and isinstance(cached, list) and len(cached) > 0:
                pts_cached = [
                    SectorRRGPoint(
                        sector=item["sector"],
                        symbol=item["symbol"],
                        rs_ratio=item["rs_ratio"],
                        rs_momentum=item["rs_momentum"],
                        quadrant=item["quadrant"],
                        day_change_pct=item.get("day_change_pct", 0.0),
                        benchmark_change_pct=item.get("benchmark_change_pct", 0.0),
                        relative_strength=item.get("relative_strength", 100.0),
                        trail=item.get("trail", []),
                        top_stocks=item.get("top_stocks", []),
                        factor_drivers=item.get("factor_drivers", []),
                    )
                    for item in cached
                ]
                with _RRG_STALE_LOCK:
                    _RRG_STALE_CACHE = (time.monotonic(), list(pts_cached))
                return pts_cached
        except Exception as e_suppressed:
            logger.debug(
                f"[analysis.sector_rotation] Non-fatal exception suppressed: {e_suppressed}"
            )

    if non_blocking:
        stale_pts: list[SectorRRGPoint] = []
        should_spawn = False
        with _RRG_STALE_LOCK:
            ts_stale, prev_pts = _RRG_STALE_CACHE
            if prev_pts and (time.monotonic() - ts_stale) < 7200.0:
                stale_pts = list(prev_pts)
            if not _RRG_BG_INFLIGHT:
                _RRG_BG_INFLIGHT = True
                should_spawn = True
        if should_spawn:

            def _bg_refresh_rrg() -> None:
                global _RRG_BG_INFLIGHT
                try:
                    get_sector_rrg_matrix(use_cache=True, non_blocking=False)
                except Exception as exc_bg:
                    logger.debug(
                        f"[analysis.sector_rotation] Background RRG refresh error: {exc_bg}"
                    )
                finally:
                    with _RRG_STALE_LOCK:
                        _RRG_BG_INFLIGHT = False

            threading.Thread(
                target=_bg_refresh_rrg, daemon=True, name="chanakya-rrg-refresh"
            ).start()
        return stale_pts

    points: list[SectorRRGPoint] = []
    benchmark_change = 0.0
    bm_closes: list[float] = []

    try:
        from market.history import get_ohlcv

        bm_df = get_ohlcv("NIFTY 50", interval="day", days=60)
        if not bm_df.empty and len(bm_df) >= 15:
            bm_closes = bm_df["close"].tolist()
    except Exception as e_suppressed:
        logger.debug(f"[analysis.sector_rotation] Non-fatal exception suppressed: {e_suppressed}")

    try:
        from market.indices import get_sector_snapshot
        from market.quotes import get_quote

        sector_snaps = {s.name: s for s in get_sector_snapshot()}
        nifty_quote = get_quote(["NSE:NIFTY 50"]).get("NSE:NIFTY 50")
        if nifty_quote:
            benchmark_change = nifty_quote.change_pct
    except Exception:
        sector_snaps = {}

    # Pre-fetch sector proxy daily histories concurrently to eliminate serial 14x I/O latency
    from concurrent.futures import ThreadPoolExecutor as _RRGPool

    proxy_closes_map: dict[str, list[float]] = {}
    if len(bm_closes) >= 15:
        unique_proxies = sorted({SECTOR_PROXY_STOCKS.get(sec, "INFY") for sec in NSE_SECTORS})

        def _fetch_proxy_closes(p_sym: str) -> tuple[str, list[float]]:
            try:
                from market.history import get_ohlcv

                p_df = get_ohlcv(p_sym, interval="day", days=60)
                if p_df is not None and not p_df.empty and len(p_df) >= 15:
                    return p_sym, p_df["close"].tolist()
            except Exception as e_suppressed:
                logger.debug(
                    f"[analysis.sector_rotation] Non-fatal proxy history error for {p_sym}: {e_suppressed}"
                )
            return p_sym, []

        pool = _RRGPool(max_workers=6)
        try:
            futs = [pool.submit(_fetch_proxy_closes, p) for p in unique_proxies]
            try:
                for fut in concurrent.futures.as_completed(futs, timeout=6.0):
                    try:
                        p_sym, closes = fut.result()
                        if closes:
                            proxy_closes_map[p_sym] = closes
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[sector_rotation] Non-fatal exception suppressed: {e_suppressed}"
                        )
            except concurrent.futures.TimeoutError:
                for fut in futs:
                    if not fut.done():
                        fut.cancel()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    for sector_name, symbol in NSE_SECTORS.items():
        snap = (
            sector_snaps.get(sector_name)
            or (sector_snaps.get("FIN_SERV") if sector_name == "CAPITAL_MARKETS" else None)
            or (sector_snaps.get("IT") if sector_name == "FINTECH" else None)
        )
        day_change = snap.change_pct if snap else 0.0
        proxy_sym = SECTOR_PROXY_STOCKS.get(sector_name, "INFY")
        constituents = SECTOR_CONSTITUENTS.get(sector_name, [proxy_sym])
        drivers = SECTOR_DRIVERS.get(sector_name, ["Sector Rotation", "Institutional Flows"])

        # Try to calculate multi-period RRG series from historical OHLCV
        rs_ratio = 100.0
        rs_momentum = 100.0
        trail: list[dict[str, float]] = []

        p_closes = proxy_closes_map.get(proxy_sym, [])
        if len(bm_closes) >= 15 and len(p_closes) >= 15:
            trail_offsets = [22, 20, 18, 16, 14, 12, 10, 8, 6, 4, 2, 0]
            for offset in trail_offsets:
                if offset < len(p_closes) and offset < len(bm_closes):
                    idx = len(p_closes) - offset
                    b_idx = len(bm_closes) - offset
                    r_pt, m_pt = compute_rrg_point_at(p_closes[:idx], bm_closes[:b_idx], period=14)
                    trail.append({"rs_ratio": r_pt, "rs_momentum": m_pt})

            if trail:
                rs_ratio = trail[-1]["rs_ratio"]
                rs_momentum = trail[-1]["rs_momentum"]

        if not trail:
            # An RRG requires the benchmark and sector history. A 1-day move
            # cannot truthfully stand in for a rotation trail.
            continue

        quadrant = _classify_quadrant(rs_ratio, rs_momentum)

        point = SectorRRGPoint(
            sector=sector_name,
            symbol=symbol,
            rs_ratio=rs_ratio,
            rs_momentum=rs_momentum,
            quadrant=quadrant,
            day_change_pct=day_change,
            benchmark_change_pct=benchmark_change,
            relative_strength=round(100.0 + (day_change - benchmark_change) * 5.0, 2),
            trail=trail,
            top_stocks=constituents,
            factor_drivers=drivers,
        )
        points.append(point)

    if points:
        with _RRG_STALE_LOCK:
            _RRG_STALE_CACHE = (time.monotonic(), list(points))
    # Save to persistent cache (15-min TTL)
    if use_cache and points:
        try:
            from engine.analysis_cache import analysis_cache

            analysis_cache.save_macro(cache_key, [p.as_dict() for p in points], ttl_minutes=15)
        except Exception as e_suppressed:
            logger.debug(
                f"[analysis.sector_rotation] Non-fatal exception suppressed: {e_suppressed}"
            )

    return points


@dataclass
class StockTailwind:
    symbol: str
    sector: str
    quadrant: str
    rs_ratio: float
    rs_momentum: float
    tailwind_score: int
    alignment: str
    analysis: str
    status: str = "AVAILABLE"
    intraday_rs: float = 0.0
    intraday_sector_change: float = 0.0
    intraday_nifty_change: float = 0.0
    intraday_alignment: str = "INTRADAY_NEUTRAL"
    rotation_velocity: Optional[float] = None

    @property
    def sector_name(self) -> str:
        return self.sector

    def __getitem__(self, item: str) -> Any:
        return getattr(self, item)

    def get(self, item: str, default: Any = None) -> Any:
        return getattr(self, item, default)

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "sector": self.sector,
            "sector_name": self.sector,
            "quadrant": self.quadrant,
            "rs_ratio": self.rs_ratio,
            "rs_momentum": self.rs_momentum,
            "tailwind_score": self.tailwind_score,
            "alignment": self.alignment,
            "analysis": self.analysis,
            "status": self.status,
            "intraday_rs": self.intraday_rs,
            "intraday_sector_change": self.intraday_sector_change,
            "intraday_nifty_change": self.intraday_nifty_change,
            "intraday_alignment": self.intraday_alignment,
            "rotation_velocity": self.rotation_velocity,
        }

    def to_dict(self) -> dict[str, Any]:
        return self.as_dict()


def get_stock_tailwind(
    symbol: str,
    rrg_matrix: Optional[dict[str, Any]] = None,
    *,
    non_blocking: bool = True,
) -> StockTailwind:
    """
    Get a stock's parent sector, its RRG quadrant, and alignment tailwind score (0-100).
    Uses STOCK_SECTOR_MAP with dynamic taxonomy fallback to SECTOR_TAXONOMY in analysis.universe.
    Incorporates real-time intraday sector relative strength (Sector % - NIFTY 50 %) to prevent
    buying into intraday sector sell-offs.
    """
    clean_sym = (
        symbol.upper()
        .replace(".NS", "")
        .replace("NSE:", "")
        .replace("BSE:", "")
        .replace("MCX:", "")
        .strip()
    )
    sector = STOCK_SECTOR_MAP.get(clean_sym)

    if not sector:
        # Dynamic fallback to SECTOR_TAXONOMY in analysis.universe
        try:
            from analysis.universe import get_stock_sector

            sec_id, _ = get_stock_sector(clean_sym)
            taxonomy_map = {
                "banking": "BANK",
                "capital_markets": "CAPITAL_MARKETS",
                "insurance": "FIN_SERV",
                "it": "IT",
                "fintech_internet": "FINTECH",
                "auto": "AUTO",
                "defence": "INFRA",
                "energy": "ENERGY",
                "metals": "METAL",
                "pharma": "PHARMA",
                "fmcg": "FMCG",
                "realty": "REALTY",
                "infra": "INFRA",
                "chemicals": "PHARMA",
                "telecom": "INFRA",
                "railways": "INFRA",
                "commodity": "METAL",
                "currency": "BROAD_MARKET",
                "etf": "BROAD_MARKET",
                "crypto": "BROAD_MARKET",
                "index": "BROAD_MARKET",
                "broad_market": "BROAD_MARKET",
            }
            sector = taxonomy_map.get(sec_id, "BROAD_MARKET")
        except Exception:
            sector = "BROAD_MARKET"

    if rrg_matrix is not None:
        matrix = rrg_matrix
    else:
        import inspect as _inspect

        _params = _inspect.signature(get_sector_rrg_matrix).parameters
        _rrg_rows = (
            get_sector_rrg_matrix(non_blocking=non_blocking)
            if "non_blocking" in _params
            else get_sector_rrg_matrix()
        )
        matrix = {p.sector: p for p in _rrg_rows}
    sector_point = matrix.get(sector)
    if not sector_point and sector in ("CAPITAL_MARKETS", "FIN_SERV"):
        sector_point = matrix.get("FIN_SERV") or matrix.get("BANK")
    elif not sector_point and sector == "FINTECH":
        sector_point = matrix.get("IT")

    if not sector_point and matrix:
        # Fallback to BROAD_MARKET point, or nearest valid sector point in matrix
        sector_point = (
            matrix.get("BROAD_MARKET") or matrix.get("INFRA") or next(iter(matrix.values()), None)
        )

    if not sector_point:
        return StockTailwind(
            symbol=clean_sym,
            sector=sector,
            quadrant="UNAVAILABLE",
            rs_ratio=0.0,
            rs_momentum=0.0,
            tailwind_score=0,
            alignment="UNAVAILABLE",
            analysis=(
                f"Sector rotation data for {sector} is unavailable because sufficient benchmark and "
                "sector price history could not be retrieved."
            ),
            intraday_rs=0.0,
            intraday_sector_change=0.0,
            intraday_nifty_change=0.0,
            intraday_alignment="UNAVAILABLE",
            rotation_velocity=None,
        )

    quad = sector_point.quadrant
    quadrant_scores = {
        "LEADING": 85,
        "IMPROVING": 70,
        "WEAKENING": 45,
        "LAGGING": 25,
    }
    base_score = quadrant_scores.get(quad, 50)
    momentum_adj = int((sector_point.rs_momentum - 100.0) * 0.5)

    # Intraday sector relative performance calculation
    sec_chg = round(float(getattr(sector_point, "day_change_pct", 0.0) or 0.0), 2)
    bm_chg = round(float(getattr(sector_point, "benchmark_change_pct", 0.0) or 0.0), 2)
    intraday_rs = round(sec_chg - bm_chg, 2)

    if intraday_rs <= -1.50:
        intraday_alignment = "SEVERE_INTRADAY_HEADWIND"
        intraday_adj = -20
    elif intraday_rs <= -0.80:
        intraday_alignment = "INTRADAY_HEADWIND"
        intraday_adj = -12
    elif intraday_rs >= 1.50:
        intraday_alignment = "STRONG_INTRADAY_TAILWIND"
        intraday_adj = +10
    elif intraday_rs >= 0.80:
        intraday_alignment = "INTRADAY_TAILWIND"
        intraday_adj = +6
    else:
        intraday_alignment = "INTRADAY_NEUTRAL"
        intraday_adj = 0

    final_score = max(10, min(95, base_score + momentum_adj + intraday_adj))

    if final_score >= 75:
        alignment = "STRONG_TAILWIND"
        desc = f"Parent sector {sector} is in LEADING quadrant with strong institutional momentum."
    elif final_score >= 60:
        alignment = "MODERATE_TAILWIND"
        desc = f"Parent sector {sector} is in IMPROVING quadrant and gaining relative strength vs Nifty."
    elif final_score >= 40:
        alignment = "NEUTRAL"
        desc = (
            f"Parent sector {sector} is in WEAKENING quadrant; outperformance momentum is slowing."
        )
    else:
        alignment = "HEADWIND"
        desc = f"Parent sector {sector} is in LAGGING quadrant; institutional outflows present."

    if intraday_alignment in ("INTRADAY_HEADWIND", "SEVERE_INTRADAY_HEADWIND"):
        desc += f" ⚠️ CAUTION: Sector is lagging NIFTY by {abs(intraday_rs):.2f}% intraday (selling pressure)."
    elif intraday_alignment in ("INTRADAY_TAILWIND", "STRONG_INTRADAY_TAILWIND"):
        desc += (
            f" ⚡ Sector exhibits strong intraday relative strength ({intraday_rs:+.2f}% vs NIFTY)."
        )

    # Rotation velocity from historical trail
    rot_velocity = None
    if getattr(sector_point, "trail", None) and len(sector_point.trail) >= 2:
        try:
            curr_mom = float(sector_point.trail[-1].get("rs_momentum", 100.0))
            prev_mom = float(sector_point.trail[-2].get("rs_momentum", 100.0))
            rot_velocity = round((curr_mom - prev_mom) / 100.0, 3)
        except Exception:
            rot_velocity = None

    return StockTailwind(
        symbol=clean_sym,
        sector=sector,
        quadrant=quad,
        rs_ratio=round(sector_point.rs_ratio, 2),
        rs_momentum=round(sector_point.rs_momentum, 2),
        tailwind_score=final_score,
        alignment=alignment,
        analysis=desc,
        intraday_rs=intraday_rs,
        intraday_sector_change=sec_chg,
        intraday_nifty_change=bm_chg,
        intraday_alignment=intraday_alignment,
        rotation_velocity=rot_velocity,
    )


def get_stock_sector_alignment(
    symbol: str,
    rrg_matrix: Optional[dict[str, Any]] = None,
) -> dict[str, Any] | StockTailwind:
    """
    Get a stock's parent sector, its RRG quadrant, and alignment tailwind score.

    Returns:
        StockTailwind object (compatible with dict access and attribute access).
    """
    return get_stock_tailwind(symbol, rrg_matrix=rrg_matrix)


def get_directional_sector_constituents(
    rrg_matrix: Optional[list[SectorRRGPoint] | dict[str, Any]] = None,
    include_all_mapped: bool = True,
    min_rs_momentum: float = 98.0,
    *,
    non_blocking: bool = False,
) -> dict[str, set[str]]:
    """
    Returns a dictionary mapping directional biases to constituent stock symbols:
      - 'BULLISH': Stocks in LEADING or IMPROVING sectors (RS-Momentum >= min_rs_momentum).
      - 'BEARISH': Stocks in LAGGING or WEAKENING sectors (RS-Momentum < 102.0).

    Enables bidirectional institutional sector tailwind confluence for both long breakout
    hunters and short/put breakdown detectors.
    """
    bullish: set[str] = set()
    bearish: set[str] = set()
    try:
        if rrg_matrix is not None:
            points = rrg_matrix
        else:
            points = get_sector_rrg_matrix(use_cache=True, non_blocking=non_blocking)

        if isinstance(points, dict):
            pts = list(points.values())
        else:
            pts = points or []

        for pt in pts:
            quad = (
                getattr(pt, "quadrant", "") if hasattr(pt, "quadrant") else pt.get("quadrant", "")
            )
            mom = float(
                getattr(pt, "rs_momentum", 100.0)
                if hasattr(pt, "rs_momentum")
                else pt.get("rs_momentum", 100.0)
            )
            sec = getattr(pt, "sector", "") if hasattr(pt, "sector") else pt.get("sector", "")

            # Bullish expansion (outperforming or turning up with positive momentum)
            if quad in ("LEADING", "IMPROVING") and mom >= min_rs_momentum:
                for sym in SECTOR_CONSTITUENTS.get(sec, []):
                    bullish.add(sym.upper())

                if include_all_mapped:
                    for sym, s_name in STOCK_SECTOR_MAP.items():
                        if s_name == sec:
                            bullish.add(sym.upper())

            # Bearish breakdown (underperforming or rolling over with negative momentum)
            elif quad in ("LAGGING", "WEAKENING") and mom < 102.0:
                for sym in SECTOR_CONSTITUENTS.get(sec, []):
                    bearish.add(sym.upper())

                if include_all_mapped:
                    for sym, s_name in STOCK_SECTOR_MAP.items():
                        if s_name == sec:
                            bearish.add(sym.upper())

    except Exception as e_rrg:
        logger.debug(
            f"[analysis.sector_rotation] Error resolving directional constituents: {e_rrg}"
        )

    return {"BULLISH": bullish, "BEARISH": bearish}


def get_leading_sector_constituents(
    rrg_matrix: Optional[list[SectorRRGPoint] | dict[str, Any]] = None,
    include_all_mapped: bool = True,
    min_rs_momentum: float = 98.0,
) -> set[str]:
    """
    Returns a set of canonical equity symbols belonging to sectors in the
    LEADING or IMPROVING RRG quadrants with RS-Momentum >= min_rs_momentum.
    """
    return get_directional_sector_constituents(
        rrg_matrix=rrg_matrix,
        include_all_mapped=include_all_mapped,
        min_rs_momentum=min_rs_momentum,
    )["BULLISH"]


def get_lagging_sector_constituents(
    rrg_matrix: Optional[list[SectorRRGPoint] | dict[str, Any]] = None,
    include_all_mapped: bool = True,
) -> set[str]:
    """
    Returns a set of canonical equity symbols belonging to sectors in the
    LAGGING or WEAKENING RRG quadrants (bearish tailwind for shorts / put buying).
    """
    return get_directional_sector_constituents(
        rrg_matrix=rrg_matrix,
        include_all_mapped=include_all_mapped,
    )["BEARISH"]
