"""
analysis/universe.py
────────────────────
Comprehensive Institutional Equities Taxonomy & Dynamic Universe Manager.

Features:
  1. Categorizes 250+ top liquid Indian equities across 11 key institutional sectors.
  2. Sub-industry classification, market cap tier (LARGE / MID / SMALL), and F&O status.
  3. Dynamic Top-Down Universe Resolver:
     - "auto_market_aware": Dynamically routes to the day's top RRG leading sectors.
     - "most_liquid_today": Top turnover & institutional favorites.
     - "volume_surges_rvol": Stocks with unusual volume expansion (RVOL >= 1.5x).
     - "multibagger_hunters": High-growth Stage 2 compounders.
     - Sector-specific presets (banking, it, auto, defence, energy, metals, pharma, fmcg, infra, chemicals).
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class StockProfile:
    symbol: str
    name: str
    sector_id: str
    sector_name: str
    sub_industry: str
    cap_tier: str  # "LARGE" | "MID" | "SMALL"
    is_fo: bool = True
    beta: float = 1.0


# ── Corporate Restructuring & Demerger Aliases (SSOT from market.instruments) ──
# Maps legacy/pre-merger symbols -> canonical post-merger symbols for EOD store
# resolution, yfinance lookups, and P&L reconciliation.
# Invariant: this dict must NEVER be empty in production -- add new corporate
# actions here as they are announced. Verified by test_symbol_ssot_integrity.py.
CORPORATE_ALIASES: dict[str, str] = {
    # HDFC Bank merger (HDFC Ltd merged into HDFC Bank, effective Jul 2023)
    "HDFC": "HDFCBANK",
    # Tata Motors DVR delisted (Oct 2024), mapped to ordinary shares
    "TATAMTRDVR": "TATAMOTORS",
    # Reliance Jio Financial Services demerger (Aug 2023)
    "JIOFIN": "JIOFIN",
    # HDFC AMC -- ticker unchanged; alias entry for forward compatibility
    "HDFCAMC": "HDFCAMC",
}


# ── Complete Institutional Equities Taxonomy ────────────────────────

SECTOR_TAXONOMY: dict[str, dict[str, Any]] = {
    "banking": {
        "name": "Banking & Financial Services",
        "icon": "🏦",
        "index_symbol": "^NSEBANK",
        "description": "Private Banks, PSU Banks, High-ROE NBFCs, and Capital Markets infrastructure.",
        "symbols": [
            "HDFCBANK",
            "ICICIBANK",
            "SBIN",
            "KOTAKBANK",
            "AXISBANK",
            "INDUSINDBK",
            "FEDERALBNK",
            "AUBANK",
            "BANDHANBNK",
            "IDFCFIRSTB",
            "BANKBARODA",
            "PNB",
            "CANBK",
            "UNIONBANK",
            "BAJFINANCE",
            "BAJAJFINSV",
            "CHOLAFIN",
            "MUTHOOTFIN",
            "SHRIRAMFIN",
            "JIOFIN",
            "INDIANB",
            "BANKINDIA",
            "MAHABANK",
            "IOB",
            "CENTRALBK",
            "UCOBANK",
            "PSB",
            "RBLBANK",
            "YESBANK",
            "UJJIVANSFB",
            "CUB",
            "KARURVYSYA",
            "ABCAPITAL",
            "BAJAJHLDNG",
            "LICHSGFIN",
            "LTF",
            "MANAPPURAM",
            "PNBHOUSING",
            "SBICARD",
            "PFC",
            "RECLTD",
            "IREDA",
            "HUDCO",
        ],
    },
    "capital_markets": {
        "name": "Capital Markets & Wealth",
        "icon": "📈",
        "index_symbol": "^CNXFIN",
        "description": "Exchanges, Depositories, AMCs, RTAs, and Wealth/Broking Infrastructure.",
        "symbols": [
            "BSE",
            "CDSL",
            "MCX",
            "KFINTECH",
            "ANANDRATHI",
            "ANGELONE",
            "360ONE",
            "MOTILALOFS",
            "CAMS",
            "HDFCAMC",
            "IEX",
            "UTIAMC",
            "NAM-INDIA",
            "NUVAMA",
            "ABSLAMC",
            "PRUDENT",
        ],
    },
    "insurance": {
        "name": "Insurance & Protection",
        "icon": "🛡️",
        "index_symbol": "^CNXFIN",
        "description": "Life Insurance, General Insurance, and Health Insurance Carriers.",
        "symbols": [
            "HDFCLIFE",
            "SBILIFE",
            "ICICIGI",
            "ICICIPRULI",
            "LICI",
            "MFSL",
            "NIACL",
            "GICRE",
            "STARHEALTH",
            "GODIGIT",
            "NIVABUPA",
        ],
    },
    "it": {
        "name": "IT, Software & Technology",
        "icon": "💻",
        "index_symbol": "^CNXIT",
        "description": "Tier-1 IT Giants, High-Growth ER&D Midcaps, and EMS Platforms.",
        "symbols": [
            "TCS",
            "INFY",
            "HCLTECH",
            "WIPRO",
            "TECHM",
            "LTIM",
            "COFORGE",
            "PERSISTENT",
            "MPHASIS",
            "KPITTECH",
            "TATAELXSI",
            "OFSS",
            "CYIENT",
            "NAUKRI",
            "MAPMYINDIA",
            "DIXON",
            "AFFLE",
            "BSOFT",
            "HAPPSTMNDS",
            "INTELLECT",
            "JUSTDIAL",
            "LATENTVIEW",
            "LTTS",
            "MASTEK",
            "NEWGEN",
            "RATEGAIN",
            "ROUTE",
            "SONATSOFTW",
            "TANLA",
            "ZENSARTECH",
            "KAYNES",
            "SYRMA",
            "PGEL",
            "SAGILITY",
        ],
    },
    "fintech_internet": {
        "name": "Fintech & Consumer Tech",
        "icon": "💳",
        "index_symbol": "^CNXIT",
        "description": "Insurtech, Digital Payments, Foodtech & Consumer Internet Platforms.",
        "symbols": [
            "POLICYBZR",
            "PAYTM",
            "ETERNAL",
            "SWIGGY",
            "NYKAA",
            "CARTRADE",
        ],
    },
    "auto": {
        "name": "Automobiles & Mobility",
        "icon": "🚗",
        "index_symbol": "^CNXAUTO",
        "description": "4W & 2W OEMs, Commercial Vehicles, EV Components, and Tyres.",
        "symbols": [
            "TATAMOTORS",
            "TMPV",
            "TMCV",
            "MARUTI",
            "M&M",
            "BAJAJ-AUTO",
            "HEROMOTOCO",
            "EICHERMOT",
            "TVSMOTOR",
            "ASHOKLEY",
            "BHARATFORG",
            "MOTHERSON",
            "SONACOMS",
            "UNOMINDA",
            "HYUNDAI",
            "ATHERENERG",
            "EXIDEIND",
            "MRF",
            "APOLLOTYRE",
            "BALKRISIND",
            "BOSCHLTD",
            "LANDMARK",
        ],
    },
    "defence": {
        "name": "Defence & Aerospace",
        "icon": "🛡️",
        "index_symbol": "^CNXINFRA",
        "description": "Defence PSUs, Precision Aerospace, Drones, Shipbuilders, and Electronic Warfare.",
        "symbols": [
            "HAL",
            "BEL",
            "MAZDOCK",
            "COCHINSHIP",
            "GRSE",
            "BDL",
            "DATAPATTNS",
            "ZENTEC",
            "SOLARINDS",
            "MTARTECH",
            "PARAS",
            "ASTRAMICRO",
            "CYIENTDLM",
        ],
    },
    "energy": {
        "name": "Energy, Power & Green Transition",
        "icon": "⚡",
        "index_symbol": "^CNXENERGY",
        "description": "Oil & Gas, Power Generation, Solar/Wind Renewables, and Power Financing.",
        "symbols": [
            "RELIANCE",
            "ONGC",
            "NTPC",
            "POWERGRID",
            "COALINDIA",
            "BPCL",
            "IOC",
            "GAIL",
            "MGL",
            "IGL",
            "ADANIGREEN",
            "ADANIENT",
            "ADANIENSOL",
            "ADANIPOWER",
            "TATAPOWER",
            "HINDPETRO",
            "PETRONET",
            "OIL",
            "GUJENERGY",
            "SUZLON",
            "INOXWIND",
            "NHPC",
            "SJVN",
            "TORNTPOWER",
            "JSWENERGY",
            "PREMIERENE",
            "WAAREEENER",
            "SWANCORP",
        ],
    },
    "metals": {
        "name": "Metals & Mining",
        "icon": "⛏️",
        "index_symbol": "^CNXMETAL",
        "description": "Integrated Steel, Aluminium, Copper, Base Metals, Pipes, and Mining.",
        "symbols": [
            "TATASTEEL",
            "JSWSTEEL",
            "HINDALCO",
            "JINDALSTEL",
            "NMDC",
            "SAIL",
            "VEDL",
            "NATIONALUM",
            "HINDZINC",
            "NMDCSTEEL",
            "RATNAMANI",
            "JINDALSAW",
            "GALLANTT",
            "GRAVITA",
            "HINDCOPPER",
            "RAMASTEEL",
            "SARDAEN",
            "SHYAMMETL",
            "WELCORP",
        ],
    },
    "pharma": {
        "name": "Pharma & Healthcare",
        "icon": "💊",
        "index_symbol": "^CNXPHARMA",
        "description": "Global Formulations, CDMO/API, Multi-speciality Hospitals, and Diagnostics.",
        "symbols": [
            "SUNPHARMA",
            "DRREDDY",
            "CIPLA",
            "DIVISLAB",
            "APOLLOHOSP",
            "LUPIN",
            "TORNTPHARM",
            "ZYDUSLIFE",
            "MANKIND",
            "MAXHEALTH",
            "FORTIS",
            "MEDANTA",
            "LALPATHLAB",
            "SYNGENE",
            "GLENMARK",
            "BIOCON",
            "AUROPHARMA",
            "IPCALAB",
            "AARTIDRUGS",
            "ABBOTINDIA",
            "AJANTPHARM",
            "ALKEM",
            "ASTRAZEN",
            "BLISSGVS",
            "CAPLIPOINT",
            "ERIS",
            "FDC",
            "GLAXO",
            "GRANULES",
            "COHANCE",
            "KIMS",
            "LAURUSLABS",
            "MARKSANS",
            "NATCOPHARM",
            "NEULANDLAB",
            "PFIZER",
            "POLYMED",
            "RAINBOW",
            "RPGLIFE",
            "SANOFI",
            "STAR",
            "THYROCARE",
            "VIJAYA",
            "YATHARTH",
        ],
    },
    "fmcg": {
        "name": "FMCG, Retail & Consumption",
        "icon": "🛒",
        "index_symbol": "^CNXFMCG",
        "description": "Staples, Discretionary Retail, Quick-Service Restaurants, and Footwear.",
        "symbols": [
            "ITC",
            "HINDUNILVR",
            "NESTLEIND",
            "BRITANNIA",
            "TATACONSUM",
            "DABUR",
            "MARICO",
            "GODREJCP",
            "COLPAL",
            "VBL",
            "TRENT",
            "DMART",
            "TITAN",
            "JUBLFOOD",
            "DEVYANI",
            "METROBRAND",
            "PAGEIND",
            "BATAINDIA",
            "RADICO",
            "ASIANPAINT",
            "CAMPUS",
            "CARYSIL",
            "DREAMFOLKS",
            "ETHOSLTD",
            "MANYAVAR",
            "SAPPHIRE",
            "WESTLIFE",
            "AVANTIFEED",
        ],
    },
    "realty": {
        "name": "Real Estate & Housing",
        "icon": "🏢",
        "index_symbol": "^CNXREALTY",
        "description": "Top Real Estate Developers, Residential & Commercial Absorption.",
        "symbols": [
            "DLF",
            "GODREJPROP",
            "OBEROIRLTY",
            "PRESTIGE",
            "PHOENIXLTD",
            "BRIGADE",
            "SOBHA",
            "ABREL",
            "LODHA",
        ],
    },
    "infra": {
        "name": "Infrastructure & Capital Goods",
        "icon": "🏗️",
        "index_symbol": "^CNXINFRA",
        "description": "Heavy Engineering, EPC, Capital Goods, Cables & Electricals, Pipes and Building Materials.",
        "symbols": [
            "LT",
            "POLYCAB",
            "KEI",
            "APARINDS",
            "RRKABEL",
            "ABB",
            "SIEMENS",
            "CGPOWER",
            "BHEL",
            "THERMAX",
            "KNRCON",
            "PNCINFRA",
            "NCC",
            "VOLTAS",
            "HAVELLS",
            "ULTRACEMCO",
            "GRASIM",
            "ASTRAL",
            "APLAPOLLO",
            "APOLLOPIPE",
            "FINPIPE",
            "PRINCEPIPE",
            "SUPREMEIND",
            "AIAENG",
            "CUMMINSIND",
            "ELECON",
            "ELECTCAST",
            "ENGINERSIN",
            "TDPOWERSYS",
            "POWERINDIA",
            "HONAUT",
            "ISGEC",
            "KPIL",
            "KIRLOSBROS",
            "KEC",
            "KIRLOSENG",
            "PRAJIND",
            "SCHAEFFLER",
            "SCHNEIDER",
            "SKFINDIA",
            "TECHNOE",
            "TIMKEN",
            "TRITURBINE",
            "VOLTAMP",
            "RESPONIND",
            "GESHIP",
            "SCI",
            "GVT&D",
        ],
    },
    "chemicals": {
        "name": "Specialty Chemicals & Agriculture",
        "icon": "🧪",
        "index_symbol": "^CNXCHEM",
        "description": "Fluorochemicals, Specialty Chem, Agrochemicals, and Fertilizers.",
        "symbols": [
            "PIIND",
            "SRF",
            "NAVINFLUOR",
            "ACUTAAS",
            "DEEPAKNTR",
            "ATUL",
            "COROMANDEL",
            "UPL",
            "TATACHEM",
            "FLUOROCHEM",
            "AETHER",
            "FINEORG",
            "CHAMBLFERT",
            "DEEPAKFERT",
            "DHANUKA",
            "FACT",
            "GNFC",
            "GSFC",
            "HIKAL",
            "NFL",
            "RCF",
            "SHARDACROP",
            "SUMICHEM",
            "TATVA",
        ],
    },
    "telecom": {
        "name": "Telecom, Ports & Logistics",
        "icon": "📡",
        "index_symbol": "^CNXINFRA",
        "description": "Telecom Giants, Major Ports, Air & Surface Freight Logistics.",
        "symbols": [
            "BHARTIARTL",
            "ADANIPORTS",
            "CONCOR",
            "DELHIVERY",
            "BLUEDART",
            "PVRINOX",
            "SUNTV",
            "ZEEL",
            "INDIGO",
            "TATACOMM",
        ],
    },
    "railways": {
        "name": "Railways, Wagons & Metros",
        "icon": "🚆",
        "index_symbol": "^CNXINFRA",
        "description": "Vande Bharat Coaches, Freight Wagons, Metro Bogies, and Railway EPC.",
        "symbols": [
            "TITAGARH",
            "TEXRAIL",
            "JWL",
            "RVNL",
            "IRFC",
            "IRCON",
            "RITES",
            "RAILTEL",
            "BEML",
        ],
    },
}


_UNIVERSES_DATA_DIR = Path(__file__).resolve().parent.parent / "data" / "universes"


def _load_bundled_universe_symbols(filename: str, fallback_symbols: list[str]) -> list[str]:
    """Loads official index constituent symbols from bundled data/universes JSON, falling back to static list."""
    try:
        p = _UNIVERSES_DATA_DIR / filename
        if not p.exists():
            p = Path("data/universes") / filename
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, list) and len(data) > 0:
                syms = [
                    d["symbol"].strip().upper()
                    for d in data
                    if isinstance(d, dict)
                    and d.get("symbol")
                    and not d["symbol"].strip().upper().startswith(("DUMMY", "TEST"))
                ]
                if syms:
                    return syms
    except Exception as e:
        logger.warning(f"[universe] Failed loading bundled symbols from {filename}: {e}")
    return fallback_symbols


def _load_bundled_company_names() -> dict[str, str]:
    """Loads comprehensive company names from bundled JSON files."""
    names = {}
    for fn in ("nse_all_eq.json", "nifty_total_market.json", "nifty500.json", "bse500.json"):
        p = _UNIVERSES_DATA_DIR / fn
        if not p.exists():
            p = Path("data/universes") / fn
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                for d in data:
                    sym = d.get("symbol", "").strip().upper()
                    name = d.get("name", "").strip()
                    if sym and name and not sym.startswith(("DUMMY", "TEST")):
                        names[sym] = name
            except Exception as e:
                logger.warning(f"[universe] Failed loading bundled company names from {fn}: {e}")
    return names


# ── Thematic Universe Presets ───────────────────────────────────────

THEMATIC_PRESETS: dict[str, dict[str, Any]] = {
    "auto_market_aware": {
        "name": "⚡ Dynamic Top-Down (Leading Sectors)",
        "description": "Automatically scans stocks in the day's 2-3 leading sectors + institutional volume breakouts.",
        "symbols": [],  # dynamically resolved at runtime
    },
    "most_liquid_today": {
        "name": "💧 High Liquidity (Top Turnover)",
        "description": "Highest daily turnover institutional favorites with minimum slippage.",
        "symbols": [
            "RELIANCE",
            "HDFCBANK",
            "ICICIBANK",
            "INFY",
            "TCS",
            "SBIN",
            "BHARTIARTL",
            "TMPV",
            "LT",
            "AXISBANK",
            "BAJFINANCE",
            "KOTAKBANK",
            "MARUTI",
            "TITAN",
            "TRENT",
            "M&M",
            "SUNPHARMA",
            "NTPC",
            "POWERGRID",
            "COALINDIA",
            "TATASTEEL",
            "HAL",
            "BEL",
            "ADANIENT",
            "ETERNAL",
        ],
    },
    "volume_surges_rvol": {
        "name": "🚀 Unusual Volume Surges",
        "description": "Stocks displaying massive institutional volume spikes (RVOL >= 1.5x).",
        "symbols": [
            "TRENT",
            "HAL",
            "BEL",
            "MAZDOCK",
            "COCHINSHIP",
            "DIXON",
            "POLYCAB",
            "BSE",
            "MCX",
            "ETERNAL",
            "SUZLON",
            "INOXWIND",
            "IREDA",
            "PERSISTENT",
            "COFORGE",
            "MAXHEALTH",
            "MANKIND",
            "CHOLAFIN",
            "FEDERALBNK",
        ],
    },
    "nifty50": {
        "name": "🏆 NIFTY 50 Bluechips",
        "description": "Top 50 largecap market leaders representing the benchmark index.",
        "symbols": [
            "RELIANCE",
            "TCS",
            "HDFCBANK",
            "INFY",
            "ICICIBANK",
            "SBIN",
            "BHARTIARTL",
            "ITC",
            "LT",
            "KOTAKBANK",
            "AXISBANK",
            "TMPV",
            "TMCV",
            "MARUTI",
            "SUNPHARMA",
            "BAJFINANCE",
            "TITAN",
            "HINDUNILVR",
            "NTPC",
            "ONGC",
            "POWERGRID",
            "TATASTEEL",
            "COALINDIA",
            "ASIANPAINT",
            "M&M",
            "ADANIENT",
            "ADANIPORTS",
            "TECHM",
            "HCLTECH",
            "WIPRO",
            "ULTRACEMCO",
            "JSWSTEEL",
            "GRASIM",
            "HEROMOTOCO",
            "EICHERMOT",
            "BAJAJ-AUTO",
            "APOLLOHOSP",
            "DRREDDY",
            "CIPLA",
            "TRENT",
            "BEL",
            "HAL",
            "ETERNAL",
            "NESTLEIND",
            "BRITANNIA",
            "DIVISLAB",
            "HINDALCO",
            "BPCL",
            "SHRIRAMFIN",
            "TATACONSUM",
        ],
    },
    "nifty500": {
        "name": "🇮🇳 NIFTY 500 Comprehensive Universe",
        "description": "Top 500 Indian listed equities across Large, Mid, and Smallcap spectrum.",
        "symbols": _load_bundled_universe_symbols(
            "nifty500.json",
            [
                "RELIANCE",
                "TCS",
                "HDFCBANK",
                "INFY",
                "ICICIBANK",
                "SBIN",
                "BHARTIARTL",
                "ITC",
                "LT",
                "KOTAKBANK",
                "AXISBANK",
                "TMPV",
                "MARUTI",
                "SUNPHARMA",
                "BAJFINANCE",
                "TITAN",
                "HINDUNILVR",
                "NTPC",
                "ONGC",
                "POWERGRID",
                "TATASTEEL",
                "COALINDIA",
                "ASIANPAINT",
                "M&M",
                "ADANIENT",
                "ADANIPORTS",
                "TECHM",
                "HCLTECH",
                "WIPRO",
                "ULTRACEMCO",
                "JSWSTEEL",
                "GRASIM",
                "HEROMOTOCO",
                "EICHERMOT",
                "BAJAJ-AUTO",
                "APOLLOHOSP",
                "DRREDDY",
                "CIPLA",
                "TRENT",
                "BEL",
                "HAL",
                "ETERNAL",
                "NESTLEIND",
                "BRITANNIA",
                "DIVISLAB",
                "HINDALCO",
                "BPCL",
                "SHRIRAMFIN",
                "TATACONSUM",
                "INDUSINDBK",
                "DLF",
                "GODREJPROP",
                "OBEROIRLTY",
                "PRESTIGE",
                "POLYCAB",
                "KEI",
                "DIXON",
                "BSE",
                "MCX",
                "PERSISTENT",
                "COFORGE",
                "KPITTECH",
                "TATAELXSI",
                "OFSS",
                "MAXHEALTH",
                "MANKIND",
                "CHOLAFIN",
                "MUTHOOTFIN",
                "JIOFIN",
                "SUZLON",
                "INOXWIND",
                "IREDA",
                "PFC",
                "REC",
                "NHPC",
                "SJVN",
                "TORNTPOWER",
                "SOLARINDS",
                "MAZDOCK",
                "COCHINSHIP",
                "BDL",
                "DATAPATTNS",
                "ZENTEC",
                "MTARTECH",
                "CYIENTDLM",
                "RADICO",
                "MEDANTA",
                "LALPATHLAB",
                "FORTIS",
                "SYNGENE",
                "GLENMARK",
                "BIOCON",
                "AUROPHARMA",
                "IPCALAB",
                "ZYDUSLIFE",
                "TORNTPHARM",
                "LUPIN",
                "ALKEM",
                "PIIND",
                "SRF",
                "NAVINFLUOR",
                "DEEPAKNTR",
                "ATUL",
                "COROMANDEL",
                "UPL",
                "TATACHEM",
                "FLUOROCHEM",
                "AETHER",
                "FINEORG",
                "GUJENERGY",
                "ABB",
                "SIEMENS",
                "CGPOWER",
                "BHEL",
                "THERMAX",
                "KNRCON",
                "PNCINFRA",
                "NCC",
                "VOLTAS",
                "HAVELLS",
                "KAYNES",
                "SYRMA",
                "ABREL",
                "PREMIERENE",
                "WAAREEENER",
                "SWANCORP",
                "MOTHERSON",
                "SONACOMS",
                "UNOMINDA",
                "EXIDEIND",
                "MRF",
                "APOLLOTYRE",
                "BALKRISIND",
                "BOSCHLTD",
                "ASHOKLEY",
                "BHARATFORG",
                "TVSMOTOR",
                "CONCOR",
                "DELHIVERY",
                "BLUEDART",
                "INDIGO",
                "PVRINOX",
                "CDSL",
                "ANGELONE",
                "HDFCAMC",
                "CAMS",
                "FEDERALBNK",
                "AUBANK",
                "BANDHANBNK",
                "IDFCFIRSTB",
                "BANKBARODA",
                "PNB",
                "CANBK",
                "UNIONBANK",
                "SAIL",
                "NMDC",
                "NATIONALUM",
                "HINDZINC",
                "JINDALSTEL",
                "APLAPOLLO",
                "HINDCOPPER",
                "RATNAMANI",
                "JINDALSAW",
                "WELCORP",
                "VBL",
                "DMART",
                "JUBLFOOD",
                "DEVYANI",
                "METRO",
                "PAGEIND",
                "BATAINDIA",
                "DABUR",
                "MARICO",
                "GODREJCP",
                "COLPAL",
                "MAPMYINDIA",
                "NAUKRI",
                "POLICYBZR",
                "AFFLE",
                "ROUTE",
                "KPITTECH",
                "TATACOMM",
                "RATEGAIN",
                "NEWGEN",
                "TANLA",
                "MAPMYINDIA",
                "JUSTDIAL",
                "SONATSOFTW",
                "BSOFT",
                "MPHASIS",
                "LTTS",
                "CYIENT",
                "ZENSARTECH",
                "INTELLECT",
                "MASTEK",
                "HAPPSTMNDS",
                "LATENTVIEW",
                "TITAGARH",
                "RAILTEL",
                "RVNL",
                "IRFC",
                "RITES",
                "IRCON",
                "TEXRAIL",
                "JWL",
                "BEML",
                "GRSE",
                "GESHIP",
                "SCI",
                "ELECON",
                "TRITURBINE",
                "KIRLOSBROS",
                "KIRLOSENG",
                "ENGINERSIN",
                "AIAENG",
                "TIMKEN",
                "SKFINDIA",
                "SCHAEFFLER",
                "CUMMINSIND",
                "VOLTAMP",
                "SCHNEIDER",
                "POWERINDIA",
                "HONAUT",
                "KEC",
                "KPIL",
                "TECHNOE",
                "PRAJIND",
                "GVT&D",
                "TDPOWERSYS",
                "GEPIL",
                "ISGEC",
                "DEEPAKFERT",
                "CHAMBLFERT",
                "GNFC",
                "GSFC",
                "RCF",
                "FACT",
                "NFL",
                "SUMICHEM",
                "SHARDACROP",
                "DHANUKA",
                "ASTRAZEN",
                "SANOFI",
                "PFIZER",
                "ABBOTINDIA",
                "GLAXO",
                "ERIS",
                "AJANTPHARM",
                "JBCHEPHARM",
                "NATCOPHARM",
                "GRANULES",
                "MARKSANS",
                "FDC",
                "CAPLIPHARM",
                "POLYMED",
                "NEULANDLAB",
                "SUVENPHAR",
                "LAURUSLABS",
                "DIVISLAB",
                "STAR",
                "SEQUENT",
                "HIKAL",
                "AARTIDRUGS",
                "RPGPHILIFE",
                "BLISSGVS",
            ],
        ),
    },
    "microcap250": {
        "name": "🌱 NIFTY Microcap 250 (High Asymmetry)",
        "description": "Nifty Microcap 250 emerging leaders before institutional discovery.",
        "symbols": _load_bundled_universe_symbols(
            "nifty_microcap250.json",
            [
                "KAYNES",
                "SYRMA",
                "DATAPATTNS",
                "ZENTEC",
                "MTARTECH",
                "CYIENTDLM",
                "PARAS",
                "ASTRA",
                "TITAGARH",
                "TEXRAIL",
                "JWL",
                "PREMIERENE",
                "WAAREEENER",
                "SWANCORP",
                "RATEGAIN",
                "NEWGEN",
                "MAPMYINDIA",
                "MAPMYINDIA",
                "LATENTVIEW",
                "HAPPSTMNDS",
                "AETHER",
                "TATVA",
                "FINEORG",
                "MEDANTA",
                "KIMS",
                "YATHARTH",
                "RAINBOW",
                "VIJAYA",
                "THYROCARE",
                "SHYAMMETL",
                "GALLANTT",
                "SARDAEN",
                "JINDALSAW",
                "WELCORP",
                "ELECTCAST",
                "RAMASTEEL",
                "GRAVITA",
                "DREAMFOLKS",
                "ETHOSLTD",
                "LANDMARK",
                "CAMPUS",
                "MANYAVAR",
                "SAPPHIRE",
                "WESTLIFE",
                "AVANTIFEED",
                "APOLLOPIPE",
                "PRINCEPIPE",
                "FINPIPE",
                "ASTRAL",
                "SUPREMEIND",
                "RESPONIND",
                "CARYSIL",
            ],
        ),
    },
    "smallcap250": {
        "name": "🚀 NIFTY Smallcap 250 Compounders",
        "description": "Nifty Smallcap 250 high-growth emerging corporate compounders.",
        "symbols": _load_bundled_universe_symbols(
            "nifty_smallcap250.json",
            [
                "KAYNES",
                "SYRMA",
                "DATAPATTNS",
                "ZENTEC",
                "MTARTECH",
                "CYIENTDLM",
                "PARAS",
                "ASTRA",
                "TITAGARH",
                "TEXRAIL",
                "JWL",
                "PREMIERENE",
                "WAAREEENER",
                "SWANCORP",
                "RATEGAIN",
                "NEWGEN",
                "MAPMYINDIA",
                "MAPMYINDIA",
                "LATENTVIEW",
                "HAPPSTMNDS",
                "AETHER",
                "TATVA",
                "FINEORG",
                "MEDANTA",
                "KIMS",
                "YATHARTH",
                "RAINBOW",
                "VIJAYA",
                "THYROCARE",
                "SHYAMMETL",
                "GALLANTT",
                "SARDAEN",
                "JINDALSAW",
                "WELCORP",
                "ELECTCAST",
                "RAMASTEEL",
                "GRAVITA",
                "DREAMFOLKS",
                "ETHOSLTD",
                "LANDMARK",
                "CAMPUS",
                "MANYAVAR",
                "SAPPHIRE",
                "WESTLIFE",
                "AVANTIFEED",
                "APOLLOPIPE",
                "PRINCEPIPE",
                "FINPIPE",
                "ASTRAL",
                "SUPREMEIND",
                "RESPONIND",
                "CARYSIL",
            ],
        ),
    },
    "midcap150": {
        "name": "📈 NIFTY Midcap 150 Growth",
        "description": "Nifty Midcap 150 high-conviction medium-sized industry champions.",
        "symbols": _load_bundled_universe_symbols(
            "nifty_midcap150.json",
            [
                "DIXON",
                "POLYCAB",
                "KEI",
                "COFORGE",
                "PERSISTENT",
                "KPITTECH",
                "TATAELXSI",
                "HAL",
                "BEL",
                "BSE",
                "MCX",
                "MAXHEALTH",
                "MANKIND",
                "CHOLAFIN",
                "SUZLON",
                "IREDA",
                "SOLARINDS",
                "MAZDOCK",
                "COCHINSHIP",
                "BDL",
                "MEDANTA",
                "AUROPHARMA",
                "LUPIN",
            ],
        ),
    },
    "nifty_total_market": {
        "name": "🏛️ NIFTY Total Market (750 Equities)",
        "description": "Top 750 Indian listed equities (Large 100 + Mid 150 + Small 250 + Micro 250).",
        "symbols": _load_bundled_universe_symbols("nifty_total_market.json", []),
    },
    "all_nse_liquid": {
        "name": "🇮🇳 All Liquid NSE Equities (~1,200+ Active)",
        "description": "Complete NSE actively listed Series EQ universe, dynamically turnover-filtered.",
        "symbols": _load_bundled_universe_symbols("nse_all_eq.json", []),
    },
    "bse500": {
        "name": "🏛️ S&P BSE 500 Equities",
        "description": "Top 500 companies listed on Bombay Stock Exchange representing over 93% of Indian market cap.",
        "symbols": _load_bundled_universe_symbols("bse500.json", []),
    },
    "all_equities_nse_bse": {
        "name": "🇮🇳 All Indian Equities (NSE + BSE Broad Universe)",
        "description": "Comprehensive universe of 2,300+ actively listed Indian equities across NSE and BSE.",
        "symbols": list(
            dict.fromkeys(
                _load_bundled_universe_symbols("nse_all_eq.json", [])
                + _load_bundled_universe_symbols("bse500.json", [])
            )
        ),
    },
    "bse_high_growth": {
        "name": "🚀 BSE & Turnaround Super-Cycles",
        "description": "High-conviction capex, deleveraging turnarounds, and thematic super-cycles (Solar, EMS, Defence, Rail, CDMO).",
        "symbols": [
            "BSE",
            "MCX",
            "CDSL",
            "ANGELONE",
            "SUZLON",
            "INOXWIND",
            "IREDA",
            "HAL",
            "BEL",
            "MAZDOCK",
            "COCHINSHIP",
            "GRSE",
            "BDL",
            "TITAGARH",
            "RVNL",
            "IRFC",
            "RAILTEL",
            "TRENT",
            "DIXON",
            "POLYCAB",
            "KEI",
            "APARINDS",
            "RRKABEL",
            "KAYNES",
            "SYRMA",
            "PREMIERENE",
            "WAAREEENER",
            "PERSISTENT",
            "COFORGE",
            "MAXHEALTH",
            "MANKIND",
            "CHOLAFIN",
            "MUTHOOTFIN",
            "JIOFIN",
            "SOLARINDS",
            "RADICO",
        ],
    },
    "multibagger_hunters": {
        "name": "💎 Multibagger Compounders",
        "description": "High-growth Stage 2 mid/smallcaps with tight VCP bases and strong fundamentals.",
        "symbols": [
            "TRENT",
            "DIXON",
            "HAL",
            "BEL",
            "BSE",
            "MCX",
            "MAZDOCK",
            "COCHINSHIP",
            "POLYCAB",
            "KEI",
            "PERSISTENT",
            "COFORGE",
            "KPITTECH",
            "MAXHEALTH",
            "MANKIND",
            "CHOLAFIN",
            "SUZLON",
            "INOXWIND",
            "IREDA",
            "SOLARINDS",
            "DATAPATTNS",
            "CYIENTDLM",
            "AETHER",
            "RADICO",
            "MEDANTA",
            "KAYNES",
            "TITAGARH",
        ],
    },
    "multibagger_all_horizons": {
        "name": "👑 All-Horizons Multibagger Master Watchlist",
        "description": "Full-spectrum institutional universe spanning Short-Term (VCP/RVOL), Mid-Term (Stage 2/CAN SLIM), and Long-Term (SMILE/ROCE).",
        "symbols": [
            "TRENT",
            "DIXON",
            "HAL",
            "BEL",
            "BSE",
            "MCX",
            "MAZDOCK",
            "COCHINSHIP",
            "GRSE",
            "BDL",
            "POLYCAB",
            "KEI",
            "APARINDS",
            "RRKABEL",
            "PERSISTENT",
            "COFORGE",
            "KPITTECH",
            "MAXHEALTH",
            "MANKIND",
            "CHOLAFIN",
            "SUZLON",
            "INOXWIND",
            "IREDA",
            "SOLARINDS",
            "DATAPATTNS",
            "CYIENTDLM",
            "KAYNES",
            "SYRMA",
            "TITAGARH",
            "TEXRAIL",
            "JWL",
            "PREMIERENE",
            "WAAREEENER",
            "SWANCORP",
            "RADICO",
            "MEDANTA",
            "KIMS",
            "YATHARTH",
            "NEWGEN",
            "RATEGAIN",
            "MAPMYINDIA",
            "AETHER",
            "TATVA",
            "FINEORG",
            "DEEPAKNTR",
            "PIIND",
            "NAVINFLUOR",
            "ETERNAL",
            "JIOFIN",
            "CDSL",
            "ANGELONE",
            "CAMS",
            "HDFCAMC",
            "DLF",
            "PRESTIGE",
            "SOBHA",
            "BRIGADE",
        ],
    },
    "commodities": {
        "name": "🛢️ MCX Commodities Futures",
        "description": "Precious metals, energy, base metals and agricultural continuous contracts.",
        "symbols": [
            "GOLD",
            "SILVER",
            "CRUDEOIL",
            "NATURALGAS",
            "COPPER",
            "ZINC",
            "ALUMINIUM",
            "LEAD",
            "COTTON",
        ],
    },
    "etfs": {
        "name": "📊 Leading Exchange Traded Funds (ETFs)",
        "description": "Benchmark equity indices, sectoral baskets, gold/silver bullion, and global tech ETFs.",
        "symbols": [
            "NIFTYBEES",
            "GOLDBEES",
            "SILVERBEES",
            "BANKBEES",
            "ITBEES",
            "AUTOBEES",
            "PHARMABEES",
            "CPSEETF",
            "JUNIORBEES",
            "MID150BEES",
            "MON100",
            "MAFANG",
            "LIQUIDBEES",
        ],
    },
    "currencies": {
        "name": "💱 Currency Derivatives (CDS / Forex)",
        "description": "Active currency pairs tracking the Indian Rupee against global major currencies.",
        "symbols": [
            "USDINR",
            "EURINR",
            "GBPINR",
            "JPYINR",
        ],
    },
    "indices": {
        "name": "📈 Benchmark & Sectoral Market Indices",
        "description": "Core broad market benchmarks and key sectoral rotation gauges.",
        "symbols": [
            "NIFTY50",
            "BANKNIFTY",
            "FINNIFTY",
            "MIDCPNIFTY",
            "SENSEX",
            "NIFTYIT",
            "NIFTYAUTO",
            "NIFTYPHARMA",
            "NIFTYFMCG",
            "NIFTYMETAL",
            "NIFTYREALTY",
            "NIFTYENERGY",
            "NIFTYINFRA",
            "NIFTYPSE",
            "NIFTYPSU",
            "NIFTYPVTBANK",
            "INDIAVIX",
        ],
    },
    "fno_universe": {
        "name": "⚡ Complete Liquid F&O Universe",
        "description": "All 222 official NSE derivatives contracts (Oct-2026 Master).",
        "symbols": [
            "360ONE",
            "ABB",
            "ABCAPITAL",
            "ACUTAAS",
            "ADANIENSOL",
            "ADANIENT",
            "ADANIGREEN",
            "ADANIPORTS",
            "ADANIPOWER",
            "ALKEM",
            "AMBER",
            "AMBUJACEM",
            "ANANDRATHI",
            "ANGELONE",
            "APARINDS",
            "APLAPOLLO",
            "APOLLOHOSP",
            "ASHOKLEY",
            "ASIANPAINT",
            "ASTRAL",
            "ATHERENERG",
            "AUBANK",
            "AUROPHARMA",
            "AXISBANK",
            "BAJAJ-AUTO",
            "BAJAJFINSV",
            "BAJFINANCE",
            "BANDHANBNK",
            "BANKBARODA",
            "BANKEX",
            "BANKINDIA",
            "BANKNIFTY",
            "BDL",
            "BEL",
            "BHARATFORG",
            "BHARTIARTL",
            "BHEL",
            "BIOCON",
            "BLUESTARCO",
            "BOSCHLTD",
            "BPCL",
            "BRITANNIA",
            "BSE",
            "CAMS",
            "CANBK",
            "CDSL",
            "CGPOWER",
            "CHOLAFIN",
            "CIPLA",
            "COALINDIA",
            "COCHINSHIP",
            "COFORGE",
            "COLPAL",
            "CONCOR",
            "COROMANDEL",
            "CROMPTON",
            "CUB",
            "CUMMINSIND",
            "DABUR",
            "DATAPATTNS",
            "DELHIVERY",
            "DIVISLAB",
            "DIXON",
            "DLF",
            "DMART",
            "DRREDDY",
            "EICHERMOT",
            "ENRIN",
            "ETERNAL",
            "FEDERALBNK",
            "FINNIFTY",
            "FORCEMOT",
            "FORTIS",
            "GAIL",
            "GLENMARK",
            "GMRAIRPORT",
            "GODFRYPHLP",
            "GODREJCP",
            "GODREJPROP",
            "GRASIM",
            "GVT&D",
            "HAL",
            "HAVELLS",
            "HCLTECH",
            "HDFCAMC",
            "HDFCBANK",
            "HDFCLIFE",
            "HEROMOTOCO",
            "HINDALCO",
            "HINDPETRO",
            "HINDUNILVR",
            "HINDZINC",
            "HYUNDAI",
            "ICICIBANK",
            "ICICIGI",
            "ICICILIFE",
            "ICICIPRULI",
            "IDEA",
            "IDFCFIRSTB",
            "INDHOTEL",
            "INDIANB",
            "INDIGO",
            "INDUSINDBK",
            "INDUSTOWER",
            "INFY",
            "INOXWIND",
            "IOC",
            "IRFC",
            "ITC",
            "JINDALSTEL",
            "JIOFIN",
            "JSWENERGY",
            "JSWSTEEL",
            "JUBLFOOD",
            "KALYANKJIL",
            "KARURVYSYA",
            "KAYNES",
            "KEI",
            "KFINTECH",
            "KOTAKBANK",
            "KPITTECH",
            "LAURUSLABS",
            "LICHSGFIN",
            "LICI",
            "LODHA",
            "LT",
            "LTF",
            "LTIM",
            "LTM",
            "LUPIN",
            "M&M",
            "MAHABANK",
            "MANAPPURAM",
            "MANKIND",
            "MARICO",
            "MARUTI",
            "MAXHEALTH",
            "MAZDOCK",
            "MCX",
            "MFSL",
            "MIDCPNIFTY",
            "MOTHERSON",
            "MOTILALOFS",
            "MPHASIS",
            "MUTHOOTFIN",
            "NAM-INDIA",
            "NATIONALUM",
            "NAUKRI",
            "NAVINFLUOR",
            "NBCC",
            "NESTLEIND",
            "NHPC",
            "NIFTY",
            "NIFTYNXT50",
            "NMDC",
            "NTPC",
            "NYKAA",
            "OBEROIRLTY",
            "OFSS",
            "OIL",
            "ONGC",
            "PAGEIND",
            "PATANJALI",
            "PAYTM",
            "PERSISTENT",
            "PETRONET",
            "PFC",
            "PGEL",
            "PHOENIXLTD",
            "PIDILITIND",
            "PIIND",
            "PNB",
            "PNBHOUSING",
            "POLICYBZR",
            "POLYCAB",
            "POWERGRID",
            "POWERINDIA",
            "PREMIERENE",
            "PRESTIGE",
            "RADICO",
            "RBLBANK",
            "RECLTD",
            "RELIANCE",
            "RVNL",
            "SAGILITY",
            "SAIL",
            "SBICARD",
            "SBILIFE",
            "SBIN",
            "SENSEX",
            "SHREECEM",
            "SHRIRAMFIN",
            "SIEMENS",
            "SOLARINDS",
            "SONACOMS",
            "SRF",
            "SUNPHARMA",
            "SUPREMEIND",
            "SUZLON",
            "SWIGGY",
            "SYRMA",
            "TATACONSUM",
            "TATAELXSI",
            "TATAMOTORS",
            "TATAPOWER",
            "TATASTEEL",
            "TCS",
            "TECHM",
            "TIINDIA",
            "TITAN",
            "TMPV",
            "TORNTPHARM",
            "TRENT",
            "TVSMOTOR",
            "UJJIVANSFB",
            "ULTRACEMCO",
            "UNIONBANK",
            "UNITDSPR",
            "UNOMINDA",
            "UPL",
            "VBL",
            "VEDL",
            "VMM",
            "VOLTAS",
            "WAAREEENER",
            "WIPRO",
            "YESBANK",
            "ZYDUSLIFE",
        ],
    },
}

# ── Multi-Asset Taxonomies ──────────────────────────────────────────

COMMODITY_TAXONOMY: dict[str, dict[str, Any]] = {
    "precious_metals": {
        "name": "Precious Metals",
        "icon": "🪙",
        "symbols": ["GOLD", "GOLDM", "GOLDPETAL", "SILVER", "SILVERM", "SILVERMIC"],
    },
    "energy_commodities": {
        "name": "Energy Commodities",
        "icon": "🛢️",
        "symbols": ["CRUDEOIL", "CRUDEOILM", "NATURALGAS", "NATGASMINI"],
    },
    "base_metals": {
        "name": "Industrial Base Metals",
        "icon": "🏗️",
        "symbols": ["COPPER", "ZINC", "ALUMINIUM", "LEAD"],
    },
    "agri_commodities": {
        "name": "Agricultural Contracts",
        "icon": "🌾",
        "symbols": ["COTTON"],
    },
}

ETF_TAXONOMY: dict[str, dict[str, Any]] = {
    "equity_etfs": {
        "name": "Equity Index ETFs",
        "icon": "📊",
        "symbols": ["NIFTYBEES", "BANKBEES", "JUNIORBEES", "MID150BEES", "CPSEETF"],
    },
    "gold_silver_etfs": {
        "name": "Gold & Silver Bullion ETFs",
        "icon": "✨",
        "symbols": ["GOLDBEES", "SILVERBEES"],
    },
    "sector_etfs": {
        "name": "Sectoral ETFs",
        "icon": "💼",
        "symbols": ["ITBEES", "AUTOBEES", "PHARMABEES"],
    },
    "global_etfs": {
        "name": "Global & US Tech ETFs",
        "icon": "🌐",
        "symbols": ["MON100", "MAFANG"],
    },
}

CURRENCY_TAXONOMY: dict[str, dict[str, Any]] = {
    "fx_pairs": {
        "name": "Currency Derivatives (CDS)",
        "icon": "💱",
        "symbols": ["USDINR", "EURINR", "GBPINR", "JPYINR"],
    },
}


# ── Stock to Sector Lookup Map (Fast Inverse Index) ─────────────────

_STOCK_TO_SECTOR: dict[str, tuple[str, str]] = {}
_STOCK_INDUSTRY: dict[str, str] = {}
_STOCK_SECTOR_SOURCE: dict[str, str] = {}

for sec_id, data in SECTOR_TAXONOMY.items():
    sec_name = data["name"]
    for sym in data["symbols"]:
        sym_clean = sym.upper().strip()
        _STOCK_TO_SECTOR[sym_clean] = (sec_id, sec_name)
        _STOCK_SECTOR_SOURCE[sym_clean] = "INSTITUTIONAL_TAXONOMY"

for com_group in COMMODITY_TAXONOMY.values():
    for sym in com_group["symbols"]:
        sym_clean = sym.upper().strip()
        _STOCK_TO_SECTOR[sym_clean] = ("commodity", "MCX Commodities")
        _STOCK_SECTOR_SOURCE[sym_clean] = "COMMODITY_TAXONOMY"

for etf_group in ETF_TAXONOMY.values():
    for sym in etf_group["symbols"]:
        sym_clean = sym.upper().strip()
        _STOCK_TO_SECTOR[sym_clean] = ("etf", "Exchange Traded Funds")
        _STOCK_SECTOR_SOURCE[sym_clean] = "ETF_TAXONOMY"

for fx_group in CURRENCY_TAXONOMY.values():
    for sym in fx_group["symbols"]:
        sym_clean = sym.upper().strip()
        _STOCK_TO_SECTOR[sym_clean] = ("currency", "Currency Derivatives")
        _STOCK_SECTOR_SOURCE[sym_clean] = "CURRENCY_TAXONOMY"


_NSE_INDUSTRY_TO_SECTOR: dict[str, tuple[str, str]] = {
    "Automobile and Auto Components": ("auto", "Automobiles & Mobility"),
    "Capital Goods": ("infra", "Infrastructure & Capital Goods"),
    "Construction": ("infra", "Infrastructure & Capital Goods"),
    "Construction Materials": ("infra", "Infrastructure & Capital Goods"),
    "Chemicals": ("chemicals", "Specialty Chemicals & Agriculture"),
    "Consumer Durables": ("fmcg", "FMCG, Retail & Consumption"),
    "Consumer Services": ("fmcg", "FMCG, Retail & Consumption"),
    "Diversified": ("infra", "Infrastructure & Capital Goods"),
    "Fast Moving Consumer Goods": ("fmcg", "FMCG, Retail & Consumption"),
    "Financial Services": ("banking", "Banking & Financial Services"),
    "Forest Materials": ("fmcg", "FMCG, Retail & Consumption"),
    "Healthcare": ("pharma", "Pharma & Healthcare"),
    "Information Technology": ("it", "IT, Software & Technology"),
    "Media Entertainment & Publication": ("telecom", "Telecom, Media & Logistics"),
    "Metals & Mining": ("metals", "Metals & Mining"),
    "Oil Gas & Consumable Fuels": ("energy", "Energy, Power & Green Transition"),
    "Power": ("energy", "Energy, Power & Green Transition"),
    "Realty": ("realty", "Real Estate & Housing"),
    "Services": ("infra", "Infrastructure & Capital Goods"),
    "Telecommunication": ("telecom", "Telecom, Ports & Logistics"),
    "Textiles": ("fmcg", "FMCG, Retail & Consumption"),
    "Utilities": ("energy", "Energy, Power & Green Transition"),
}

_GICS_SECTOR_TO_SECTOR: dict[str, tuple[str, str]] = {
    "Real Estate": ("realty", "Real Estate & Housing"),
    "Financial Services": ("banking", "Banking & Financial Services"),
    "Financials": ("banking", "Banking & Financial Services"),
    "Technology": ("it", "IT, Software & Technology"),
    "Information Technology": ("it", "IT, Software & Technology"),
    "Healthcare": ("pharma", "Pharma & Healthcare"),
    "Consumer Defensive": ("fmcg", "FMCG, Retail & Consumption"),
    "Consumer Cyclical": ("auto", "Automobiles & Mobility"),
    "Industrials": ("infra", "Infrastructure & Capital Goods"),
    "Basic Materials": ("metals", "Metals & Mining"),
    "Energy": ("energy", "Energy, Power & Green Transition"),
    "Utilities": ("energy", "Energy, Power & Green Transition"),
    "Communication Services": ("telecom", "Telecom, Ports & Logistics"),
}


_INDEX_SECTOR_ALIASES = frozenset(
    {
        "NIFTY",
        "NIFTY 50",
        "NIFTY50",
        "CNX NIFTY",
        "NSEI",
        "^NSEI",
        "BANKNIFTY",
        "NIFTY BANK",
        "NSEBANK",
        "^NSEBANK",
        "FINNIFTY",
        "NIFTY FIN SERVICE",
        "NIFTY FINANCIAL SERVICES",
        "MIDCPNIFTY",
        "NIFTY MID SELECT",
        "SENSEX",
        "SENSEX 50",
        "BANKEX",
        "FOCIT",
        "BSE FOCUSED IT",
        "NIFTYNXT50",
        "NIFTYFPI",
        "CRSLDX",
        "^CRSLDX",
        "INDIAVIX",
    }
)

_COMMODITY_EXTRA_ALIASES = frozenset(
    {
        "SILMIC",
        "SILVERMIC",
        "NATGASMINI",
        "CRUDEOILM",
        "GOLDM",
        "GOLDPETAL",
        "LEAD",
        "COTTON",
    }
)

_SYMBOL_SECTOR_ALIASES: dict[str, tuple[str, str]] = {
    "LTM": ("it", "IT, Software & Technology"),
    "ICICILIFE": ("insurance", "Insurance & Protection"),
    "FORCEMOT": ("auto", "Automobiles & Mobility"),
    "TIINDIA": ("auto", "Automobiles & Mobility"),
    "VMM": ("fmcg", "FMCG, Retail & Consumption"),
    "UNITDSPR": ("fmcg", "FMCG, Retail & Consumption"),
    "PATANJALI": ("fmcg", "FMCG, Retail & Consumption"),
    "KALYANKJIL": ("fmcg", "FMCG, Retail & Consumption"),
    "GODFRYPHLP": ("fmcg", "FMCG, Retail & Consumption"),
    "BLUESTARCO": ("fmcg", "FMCG, Retail & Consumption"),
    "CROMPTON": ("fmcg", "FMCG, Retail & Consumption"),
    "INDHOTEL": ("fmcg", "FMCG, Retail & Consumption"),
    "GMRAIRPORT": ("infra", "Infrastructure & Capital Goods"),
    "NBCC": ("infra", "Infrastructure & Capital Goods"),
    "SHREECEM": ("infra", "Infrastructure & Capital Goods"),
    "IDEA": ("telecom", "Telecom, Ports & Logistics"),
    "INDUSTOWER": ("telecom", "Telecom, Ports & Logistics"),
    "PIDILITIND": ("chemicals", "Specialty Chemicals & Agriculture"),
    "APLLTD": ("pharma", "Pharma & Healthcare"),
    "BENGALASM": ("banking", "Banking & Financial Services"),
    "COMFINTE": ("capital_markets", "Capital Markets & Wealth"),
    "PRISMX": ("capital_markets", "Capital Markets & Wealth"),
    "YOGI": ("banking", "Banking & Financial Services"),
    "ZSARACOM": ("banking", "Banking & Financial Services"),
    "DISAQ": ("infra", "Infrastructure & Capital Goods"),
    "ELITECON": ("infra", "Infrastructure & Capital Goods"),
    "ESSENTIA": ("fmcg", "FMCG, Retail & Consumption"),
    "CRAVATEX": ("fmcg", "FMCG, Retail & Consumption"),
    "MCCHRLS-B": ("fmcg", "FMCG, Retail & Consumption"),
    "SHERVANI": ("infra", "Infrastructure & Capital Goods"),
    "TOYAMSL": ("fmcg", "FMCG, Retail & Consumption"),
    "SAB": ("infra", "Infrastructure & Capital Goods"),
    "SIEL": ("fmcg", "FMCG, Retail & Consumption"),
    "VTMLTD": ("fmcg", "FMCG, Retail & Consumption"),
    "ALEMBICLTD": ("pharma", "Pharma & Healthcare"),
    "BIRLAMONEY": ("capital_markets", "Capital Markets & Wealth"),
    "CARERATING": ("capital_markets", "Capital Markets & Wealth"),
    "ICRA": ("capital_markets", "Capital Markets & Wealth"),
    "PNBGILTS": ("capital_markets", "Capital Markets & Wealth"),
    "MTNL": ("telecom", "Telecom, Ports & Logistics"),
    "NDTV": ("telecom", "Telecom, Ports & Logistics"),
    "DBCORP": ("telecom", "Telecom, Ports & Logistics"),
    "HATHWAY": ("telecom", "Telecom, Ports & Logistics"),
    "JAGRAN": ("telecom", "Telecom, Ports & Logistics"),
    "EASEMYTRIP": ("telecom", "Telecom, Ports & Logistics"),
    "YATRA": ("telecom", "Telecom, Ports & Logistics"),
    "DELTACORP": ("fmcg", "FMCG, Retail & Consumption"),
    "WONDERLA": ("fmcg", "FMCG, Retail & Consumption"),
    "RAYMOND": ("fmcg", "FMCG, Retail & Consumption"),
    "SHOPERSTOP": ("fmcg", "FMCG, Retail & Consumption"),
    "TTKPRESTIG": ("fmcg", "FMCG, Retail & Consumption"),
    "SYMPHONY": ("fmcg", "FMCG, Retail & Consumption"),
    "EMUDHRA": ("it", "IT, Software & Technology"),
    "SUBEXLTD": ("it", "IT, Software & Technology"),
    "EXPLEOSOL": ("it", "IT, Software & Technology"),
    "NOCIL": ("chemicals", "Specialty Chemicals & Agriculture"),
    "VINATIORGA": ("chemicals", "Specialty Chemicals & Agriculture"),
    "GALAXYSURF": ("chemicals", "Specialty Chemicals & Agriculture"),
    "CAMLINFINE": ("chemicals", "Specialty Chemicals & Agriculture"),
    "KIOCL": ("metals", "Metals & Mining"),
    "MUKANDLTD": ("metals", "Metals & Mining"),
}


def _infer_sector_from_name(name: str) -> tuple[str, str] | None:
    """Deterministic 0ms offline sector inference from registered equity company name."""
    n = f" {name.upper()} "
    if not n.strip():
        return None
    if any(
        k in n
        for k in (
            " EXCHANGE",
            " DEPOSITORY",
            " BROKING",
            " BROKERS",
            " ASSET MANAGEMENT",
            " WEALTH ",
            " SECURITIES",
            " CAPITAL MARKET",
            " FISCAL ",
            " PORTFOLIO",
            " RATINGS",
        )
    ):
        return ("capital_markets", "Capital Markets & Wealth")
    if any(k in n for k in (" INSURANCE", " ASSURANCE", " LIFE INSUR")):
        return ("insurance", "Insurance & Protection")
    if any(k in n for k in (" FINTECH", " PAYMENTS", " INSURTECH", " E-SERVICES")):
        return ("fintech_internet", "Fintech & Consumer Tech")
    if any(
        k in n
        for k in (
            " BANK",
            " FINANCE",
            " FINANCIAL",
            " FINVEST",
            " FINSERV",
            " FINTRADE",
            " HOUSING FIN",
            " LEASING",
            " CREDIT",
            " INVESTMENT",
            " HOLDINGS",
            " MERCANTILE",
            " CAPITAL",
            " VENTURES",
            " MERCHANTS",
            " COMMERCIAL",
        )
    ):
        return ("banking", "Banking & Financial Services")
    if any(
        k in n
        for k in (
            " PHARMA",
            " HEALTH",
            " HOSPITAL",
            " DIAGNOSTIC",
            " LABS",
            " LABORATOR",
            " MEDIC",
            " DRUGS",
            " BIOSCIENCE",
            " BIOTECH",
            " BIO TECH",
            " LIFESCIENCES",
            " PARENTERALS",
            " OPHTHALMIC",
        )
    ):
        return ("pharma", "Pharma & Healthcare")
    if any(
        k in n
        for k in (
            " SOFTWARE",
            " INFOTECH",
            " TECHNOLOG",
            " SYSTEMS",
            " DIGITAL",
            " SEMICONDUCTOR",
            " TECH ",
            " DATA ",
            " KNOWLEDGEWARE",
            " INFOMEDIA",
        )
    ):
        return ("it", "IT, Software & Technology")
    if any(
        k in n
        for k in (
            " CHEM",
            " FERTILIZ",
            " AGROCHEM",
            " PETROCHEM",
            " ORGANICS",
            " RASAYAN",
            " FLUORIDE",
            " PLASTIC",
            " SURFACTANTS",
            " DYES",
            " PIGMENT",
            " RESIN",
            " ADHESIVE",
            " POLYMER",
            " KARPOORAM",
            " SRAAC",
            " INDOKEM",
        )
    ):
        return ("chemicals", "Specialty Chemicals & Agriculture")
    if any(
        k in n
        for k in (
            " STEEL",
            " METAL",
            " METCAST",
            " ALUMIN",
            " COPPER",
            " ZINC",
            " IRON",
            " ALLOY",
            " MINING",
            " MINES",
            " COAL",
            " WIRE ",
            " WELDING",
            " CASTING",
            " FORGING",
            " NILE ",
        )
    ):
        return ("metals", "Metals & Mining")
    if any(
        k in n
        for k in (
            " AUTO",
            " MOTOR",
            " VEHICLES",
            " MOBILITY",
            " TYRE",
            " TIRE",
            " TRACTOR",
            " AXLE",
            " GEAR",
            " WHEELS",
            " BEARINGS",
            " SEATS",
            " CYCLES",
            " PISTONS",
            " VALVES",
        )
    ):
        return ("auto", "Automobiles & Mobility")
    if any(
        k in n
        for k in (
            " POWER",
            " ENERGY",
            " SOLAR",
            " WIND",
            " PETROL",
            " GAS ",
            " OIL ",
            " HYDRO",
            " THERMAL",
            " RESOURCES",
            " GREEN ",
            " EXPLORATION",
        )
    ):
        return ("energy", "Energy, Power & Green Transition")
    if any(
        k in n
        for k in (
            " REALTY",
            " REAL ESTATE",
            " SMARTSPACES",
            " PROPTECH",
            " SUPERSTRUCTURES",
            " LAND ASSETS",
            " DEVELOPER",
            " BUILDCON",
            " BUILDWELL",
            " HOUSING",
            " TOWNSHIP",
            " PRIME PROJECT",
            " DEVCON",
        )
    ):
        return ("realty", "Real Estate & Housing")
    if any(
        k in n
        for k in (
            " TELECOM",
            " TELEFILMS",
            " CABLE",
            " LOGISTICS",
            " ALLCARGO",
            " TERMINALS",
            " SHIPPING",
            " SHIP ",
            " PORT ",
            " CARGO",
            " EXPRESS",
            " AVIATION",
            " AIR SERVICE",
            " CONTAINER",
            " TRANSMISSION",
            " FREIGHT",
            " EXIM",
            " MEDIA",
            " BROADCAST",
            " ENTERTAINMENT",
            " STUDIOS",
        )
    ):
        return ("telecom", "Telecom, Ports & Logistics")
    if any(
        k in n
        for k in (
            " INFRA",
            " CEMENT",
            " CONSTRUCT",
            " ENGINEER",
            " CABLES",
            " ELECTRICAL",
            " PIPES",
            " CERAMIC",
            " GLASS",
            " BIJLEE",
            " UTILITIES",
            " PROJECTS",
            " MANUFACTURING",
            " RECYCLING",
            " MAGNET",
            " INDUSTRIAL",
            " GRAVURES",
            " SPRINGS",
            " INSTRUMENT",
            " OVERSEAS",
            " ENTERPRISES",
            " INDUSTRIES",
            " UDYOG",
            " CONCEPT",
            " ALLIANCE",
            " CORPORATION",
            " COMPANY",
            " INDIA LIMITED",
        )
    ):
        return ("infra", "Infrastructure & Capital Goods")
    if any(
        k in n
        for k in (
            " TEXTILE",
            " TEXWORLD",
            " SPINTEX",
            " SYNTEX",
            " COTTON",
            " HOSIERY",
            " APPAREL",
            " SPINNING",
            " SUGAR",
            " TEA ",
            " COFFEE",
            " FOODS",
            " FOOD ",
            " BEVERAGE",
            " BREWER",
            " RETAIL",
            " CONSUMER",
            " HOTEL",
            " RESORT",
            " PAPER",
            " AGRO ",
            " AGROLIFE",
            " NATURAL PRODUCTS",
            " SWADISHT",
            " DECOR",
            " BEADS",
            " EXPORTS",
            " JEWEL",
            " GOLD ",
            " CHOCOLATE",
            " DAIRY",
            " MILK",
            " PLANTATION",
            " MILL",
            " DISTILLER",
            " FASHION",
            " FABRICS",
            " SPORT",
            " SOLVEX",
            " FEED",
            " WOOD ",
            " RAFFIA",
            " WATERBASE",
            " SEAFOOD",
            " INTERNATIONAL",
            " SEEDS",
            " VALVES",
            " PISTONS",
            " RINGS",
            " CAST",
        )
    ):
        return ("fmcg", "FMCG, Retail & Consumption")
    return None


def _load_bundled_index_sectors() -> None:
    """Ingests official constituent industry classifications from bundled Nifty & BSE datasets."""
    for idx_sym in _INDEX_SECTOR_ALIASES:
        _STOCK_TO_SECTOR.setdefault(idx_sym, ("index", "Market Indices"))
        _STOCK_SECTOR_SOURCE.setdefault(idx_sym, "INDEX_TAXONOMY")
    for com_sym in _COMMODITY_EXTRA_ALIASES:
        _STOCK_TO_SECTOR.setdefault(com_sym, ("commodity", "MCX Commodities"))
        _STOCK_SECTOR_SOURCE.setdefault(com_sym, "COMMODITY_TAXONOMY")
    for alias_sym, alias_sec in _SYMBOL_SECTOR_ALIASES.items():
        _STOCK_TO_SECTOR.setdefault(alias_sym, alias_sec)
        _STOCK_SECTOR_SOURCE.setdefault(alias_sym, "INSTITUTIONAL_TAXONOMY")

    for fn in ("nifty_total_market.json", "nifty500.json", "bse500.json"):
        p = _UNIVERSES_DATA_DIR / fn
        if not p.exists():
            p = Path("data/universes") / fn
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                for d in data:
                    sym = d.get("symbol", "").strip().upper()
                    ind = d.get("industry", "").strip()
                    if sym and ind:
                        if sym not in _STOCK_INDUSTRY:
                            _STOCK_INDUSTRY[sym] = ind
                        mapped = _NSE_INDUSTRY_TO_SECTOR.get(ind)
                        if mapped:
                            if sym not in _STOCK_TO_SECTOR:
                                _STOCK_TO_SECTOR[sym] = mapped
                                _STOCK_SECTOR_SOURCE[sym] = fn.replace(".json", "").upper()
                            try:
                                from market.instruments import canonical_symbol

                                canon = canonical_symbol(sym)
                                if canon and canon not in _STOCK_TO_SECTOR:
                                    _STOCK_TO_SECTOR[canon] = mapped
                                    _STOCK_SECTOR_SOURCE[canon] = fn.replace(".json", "").upper()
                            except Exception as e_suppressed:
                                logger.debug(
                                    f"[universe] Canonical symbol sector mapping non-fatal: {e_suppressed}"
                                )
            except Exception as e:
                logger.warning(f"[universe] Failed loading bundled index sectors from {fn}: {e}")

    # Offline enrichment pass over full nse_all_eq.json using deterministic company-name classification
    p_all = _UNIVERSES_DATA_DIR / "nse_all_eq.json"
    if not p_all.exists():
        p_all = Path("data/universes/nse_all_eq.json")
    if p_all.exists():
        try:
            all_rows = json.loads(p_all.read_text(encoding="utf-8"))
            for d in all_rows:
                if not isinstance(d, dict):
                    continue
                sym = str(d.get("symbol") or "").strip().upper()
                if not sym or sym in _STOCK_TO_SECTOR:
                    continue
                name = str(d.get("name") or "")
                inferred = _infer_sector_from_name(name)
                if inferred:
                    _STOCK_TO_SECTOR[sym] = inferred
                    _STOCK_SECTOR_SOURCE[sym] = "NSE_ALL_EQ_NAME"
        except Exception as e_all:
            logger.debug(f"[universe] Offline nse_all_eq enrichment skipped: {e_all}")


_load_bundled_index_sectors()


def get_stock_sector(symbol: str) -> tuple[str, str]:
    """
    Returns (sector_id, sector_name) for a given symbol.
    Uses:
      1. Institutional in-memory fast inverse index (NIFTY Total Market, BSE 500, F&O, Indices).
      2. Dynamic GICS/Industry metadata discovery for newly listed / BSE equities.
      3. Defaults to ("broad_market", "Broad Market") if completely unclassified.
    """
    from market.instruments import canonical_symbol

    raw_u = str(symbol or "").strip().upper()
    clean = canonical_symbol(symbol)
    clean_u = clean.upper()
    if raw_u in _INDEX_SECTOR_ALIASES or clean_u in _INDEX_SECTOR_ALIASES:
        return ("index", "Market Indices")
    if clean_u in _COMMODITY_EXTRA_ALIASES:
        return ("commodity", "MCX Commodities")
    if (
        clean_u.startswith("CRYPTO:")
        or clean_u.endswith("USDT")
        or clean_u.endswith("USDC")
        or clean_u.endswith("BTC")
        or clean_u in ("BTC", "ETH", "SOL", "BNB", "XRP", "DOGE")
    ):
        return ("crypto", "Crypto 24x7")

    if clean in _STOCK_TO_SECTOR:
        return _STOCK_TO_SECTOR[clean]
    if clean_u in _STOCK_TO_SECTOR:
        return _STOCK_TO_SECTOR[clean_u]

    # Dynamic fallback: check local eod_store SQLite company_fundamentals (0ms local query)
    try:
        from engine.eod_store import _get_connection

        conn = _get_connection()
        row = conn.execute(
            "SELECT sector, industry FROM company_fundamentals WHERE symbol = ?",
            (clean,),
        ).fetchone()
        if row and row["sector"]:
            gics_sec = row["sector"].strip()
            gics_ind = (row["industry"] or "").lower()
            mapped = _GICS_SECTOR_TO_SECTOR.get(gics_sec)
            if not mapped:
                # Sub-industry heuristics
                if any(
                    k in gics_ind
                    for k in (
                        "exchange",
                        "depository",
                        "brok",
                        "capital market",
                        "asset management",
                        "wealth",
                    )
                ):
                    mapped = ("capital_markets", "Capital Markets & Wealth")
                elif "insurance" in gics_ind or "assurance" in gics_ind:
                    mapped = ("insurance", "Insurance & Protection")
                elif any(k in gics_ind for k in ("fintech", "insurtech", "payment")):
                    mapped = ("fintech_internet", "Fintech & Consumer Tech")
                elif "bank" in gics_ind or "finance" in gics_ind:
                    mapped = ("banking", "Banking & Financial Services")
                elif "software" in gics_ind or "tech" in gics_ind:
                    mapped = ("it", "IT, Software & Technology")
                elif "pharma" in gics_ind or "health" in gics_ind or "hospital" in gics_ind:
                    mapped = ("pharma", "Pharma & Healthcare")
                elif "auto" in gics_ind or "vehicle" in gics_ind:
                    mapped = ("auto", "Automobiles & Mobility")
                elif "real estate" in gics_ind or "realt" in gics_ind:
                    mapped = ("realty", "Real Estate & Housing")
                elif "steel" in gics_ind or "metal" in gics_ind or "mining" in gics_ind:
                    mapped = ("metals", "Metals & Mining")
                elif (
                    "power" in gics_ind
                    or "energy" in gics_ind
                    or "oil" in gics_ind
                    or "solar" in gics_ind
                ):
                    mapped = ("energy", "Energy, Power & Green Transition")
                elif "chemical" in gics_ind or "fertiliz" in gics_ind:
                    mapped = ("chemicals", "Specialty Chemicals & Agriculture")
                else:
                    mapped = ("infra", "Infrastructure & Capital Goods")

            if mapped:
                _STOCK_TO_SECTOR[clean] = mapped
                _STOCK_SECTOR_SOURCE[clean] = "SQLITE_FUNDAMENTALS"
                if row["industry"]:
                    _STOCK_INDUSTRY[clean] = row["industry"]
                return mapped
    except Exception as e:
        logger.warning(f"[universe] Failed querying sqlite fundamentals sector for {clean}: {e}")

    # Dynamic fallback: query analysis.fundamental.analyse
    try:
        from analysis.fundamental import analyse

        fund = analyse(clean)
        if fund and getattr(fund, "sector", None):
            gics_sec = str(fund.sector).strip()
            mapped = _GICS_SECTOR_TO_SECTOR.get(gics_sec)
            if not mapped:
                gics_ind = (str(getattr(fund, "industry", "")) or "").lower()
                if (
                    "real estate" in gics_ind
                    or "realt" in gics_ind
                    or "real estate" in gics_sec.lower()
                ):
                    mapped = ("realty", "Real Estate & Housing")
                elif any(
                    k in gics_ind
                    for k in (
                        "exchange",
                        "depository",
                        "brok",
                        "capital market",
                        "asset management",
                        "wealth",
                    )
                ):
                    mapped = ("capital_markets", "Capital Markets & Wealth")
                elif "insurance" in gics_ind:
                    mapped = ("insurance", "Insurance & Protection")
                elif any(k in gics_ind for k in ("fintech", "insurtech", "payment")):
                    mapped = ("fintech_internet", "Fintech & Consumer Tech")
                elif "bank" in gics_ind or "finance" in gics_ind:
                    mapped = ("banking", "Banking & Financial Services")
                elif "tech" in gics_ind or "software" in gics_ind:
                    mapped = ("it", "IT, Software & Technology")
                elif "pharma" in gics_ind or "health" in gics_ind:
                    mapped = ("pharma", "Pharma & Healthcare")
                elif "auto" in gics_ind:
                    mapped = ("auto", "Automobiles & Mobility")
                elif "steel" in gics_ind or "metal" in gics_ind:
                    mapped = ("metals", "Metals & Mining")
                elif "power" in gics_ind or "energy" in gics_ind:
                    mapped = ("energy", "Energy, Power & Green Transition")
                elif "chemical" in gics_ind:
                    mapped = ("chemicals", "Specialty Chemicals & Agriculture")
            if mapped:
                _STOCK_TO_SECTOR[clean] = mapped
                _STOCK_SECTOR_SOURCE[clean] = "DYNAMIC_FUNDAMENTALS"
                if getattr(fund, "industry", None):
                    _STOCK_INDUSTRY[clean] = fund.industry
                return mapped
    except Exception as e:
        logger.warning(f"[universe] Failed querying dynamic fundamentals sector for {clean}: {e}")

    # Default to broad market and memoize in _STOCK_TO_SECTOR.
    _STOCK_TO_SECTOR[clean] = ("broad_market", "Broad Market")
    _STOCK_SECTOR_SOURCE[clean] = "BROAD_MARKET_DEFAULT"
    return ("broad_market", "Broad Market")


COMPANY_NAMES: dict[str, str] = {
    "RELIANCE": "Reliance Industries Ltd",
    "TCS": "Tata Consultancy Services Ltd",
    "HDFCBANK": "HDFC Bank Ltd",
    "ICICIBANK": "ICICI Bank Ltd",
    "INFY": "Infosys Ltd",
    "BHARTIARTL": "Bharti Airtel Ltd",
    "ITC": "ITC Ltd",
    "SBIN": "State Bank of India",
    "LICI": "Life Insurance Corp of India",
    "HINDUNILVR": "Hindustan Unilever Ltd",
    "LT": "Larsen & Toubro Ltd",
    "BAJFINANCE": "Bajaj Finance Ltd",
    "HCLTECH": "HCL Technologies Ltd",
    "MARUTI": "Maruti Suzuki India Ltd",
    "SUNPHARMA": "Sun Pharmaceutical Industries Ltd",
    "ADANIENT": "Adani Enterprises Ltd",
    "KOTAKBANK": "Kotak Mahindra Bank Ltd",
    "TATAMOTORS": "Tata Motors Ltd",
    "AXISBANK": "Axis Bank Ltd",
    "NTPC": "NTPC Ltd",
    "ONGC": "Oil & Natural Gas Corp Ltd",
    "POWERGRID": "Power Grid Corp of India Ltd",
    "TITAN": "Titan Company Ltd",
    "COALINDIA": "Coal India Ltd",
    "TATASTEEL": "Tata Steel Ltd",
    "BAJAJFINSV": "Bajaj Finserv Ltd",
    "M&M": "Mahindra & Mahindra Ltd",
    "ASIANPAINT": "Asian Paints Ltd",
    "SIEMENS": "Siemens Ltd",
    "HAL": "Hindustan Aeronautics Ltd",
    "BEL": "Bharat Electronics Ltd",
    "TRENT": "Trent Ltd",
    "DIXON": "Dixon Technologies Ltd",
    "BSE": "BSE Ltd",
    "MCX": "Multi Commodity Exchange of India Ltd",
    "COFORGE": "Coforge Ltd",
    "PERSISTENT": "Persistent Systems Ltd",
    "DIVISLAB": "Divi's Laboratories Ltd",
    "POLYCAB": "Polycab India Ltd",
    "ETERNAL": "Eternal Ltd (formerly Zomato Ltd)",
    "TITAGARH": "Titagarh Rail Systems Ltd",
    "TEXRAIL": "Texmaco Rail & Engineering Ltd",
    "JWL": "Jupiter Wagons Ltd",
    "RVNL": "Rail Vikas Nigam Ltd",
    "IRFC": "Indian Railway Finance Corp Ltd",
    "IRCON": "Ircon International Ltd",
    "RITES": "RITES Ltd",
    "RAILTEL": "RailTel Corporation of India Ltd",
    "BEML": "BEML Ltd",
    "KAYNES": "Kaynes Technology India Ltd",
    "SYRMA": "Syrma SGS Technology Ltd",
    "PREMIERENE": "Premier Energies Ltd",
    "WAAREEENER": "Waaree Energies Ltd",
    "SUZLON": "Suzlon Energy Ltd",
    "INOXWIND": "Inox Wind Ltd",
    "IREDA": "Indian Renewable Energy Development Agency Ltd",
    "MAZDOCK": "Mazagon Dock Shipbuilders Ltd",
    "COCHINSHIP": "Cochin Shipyard Ltd",
    "GRSE": "Garden Reach Shipbuilders Ltd",
    "BDL": "Bharat Dynamics Ltd",
    "ADANIPOWER": "Adani Power Ltd",
    "TMPV": "Tata Motors Passenger Vehicles Ltd",
    "TMCV": "Tata Motors Ltd (Commercial Vehicles)",
    "MAPMYINDIA": "C.E. Info Systems Ltd (MapMyIndia)",
    "UNOMINDA": "Uno Minda Ltd",
    "RECLTD": "REC Ltd",
    "POWERINDIA": "Hitachi Energy India Ltd",
    "KPIL": "Kalpataru Projects International Ltd",
    "KIRLOSBROS": "Kirloskar Brothers Ltd",
    "GESHIP": "The Great Eastern Shipping Co Ltd",
    "ABREL": "Aditya Birla Real Estate Ltd",
    "SWANCORP": "Swan Corp Ltd",
    "ASTRAMICRO": "Astra Microwave Products Ltd",
    "CAPLIPOINT": "Caplin Point Laboratories Ltd",
    "RPGLIFE": "RPG Life Sciences Ltd",
    "METROBRAND": "Metro Brands Ltd",
    "HYUNDAI": "Hyundai Motor India Ltd",
    "ATHERENERG": "Ather Energy Ltd",
    "SAGILITY": "Sagility India Ltd",
    "KFINTECH": "KFin Technologies Ltd",
    "KALYANKJIL": "Kalyan Jewellers India Ltd",
    "PGEL": "PG Electroplast Ltd",
    "ACUTAAS": "Acutaas Chemicals Ltd",
    "APARINDS": "Apar Industries Ltd",
    "COROMANDEL": "Coromandel International Ltd",
    "CUB": "City Union Bank Ltd",
    "DATAPATTNS": "Data Patterns (India) Ltd",
    "ICICILIFE": "ICICI Prudential Life Insurance Co Ltd",
    "KARURVYSYA": "Karur Vysya Bank Ltd",
    "LTM": "LTIMindtree Ltd",
    "NAVINFLUOR": "Navin Fluorine International Ltd",
}

# Update company names from bundled official index constituent datasets
COMPANY_NAMES.update(_load_bundled_company_names())

_n500_symbols = set(THEMATIC_PRESETS.get("nifty500", {}).get("symbols", []))
_MID_CAP_SET = set(THEMATIC_PRESETS.get("midcap150", {}).get("symbols", []))
_SMALL_CAP_SET = set(THEMATIC_PRESETS.get("smallcap250", {}).get("symbols", []))
_MICRO_CAP_SET = set(THEMATIC_PRESETS.get("microcap250", {}).get("symbols", []))

# SEBI Categorization Standard: Top 100 Equities (Nifty 50 + Nifty Next 50) = Large Cap
_NIFTY_NEXT_50_CORE = {
    "ADANIPOWER",
    "ABB",
    "DMART",
    "HAL",
    "BEL",
    "ETERNAL",
    "ETERNAL",
    "TMPV",
    "TMCV",
    "TATAMOTORS",
    "HYUNDAI",
    "SWIGGY",
    "TRENT",
    "AMBUJACEM",
    "BANKBARODA",
    "BOSCHLTD",
    "CANBK",
    "CHOLAFIN",
    "COLPAL",
    "DLF",
    "GAIL",
    "GODREJCP",
    "HAVELLS",
    "ICICIGI",
    "ICICIPRULI",
    "INDIGO",
    "IOC",
    "IRCTC",
    "JINDALSTEL",
    "JIOFIN",
    "LTIM",
    "MOTHERSON",
    "NAUKRI",
    "PIDILITIND",
    "PFC",
    "PNB",
    "RECLTD",
    "SHRIRAMFIN",
    "SIEMENS",
    "TORNTPHARM",
    "TVSHLTD",
    "UNITDSPR",
    "VBL",
    "VEDL",
    "ZYDUSLIFE",
}

_LARGE_CAP_SET = (
    set(THEMATIC_PRESETS.get("nifty50", {}).get("symbols", []))
    | set(s for s in _n500_symbols if s not in _MID_CAP_SET and s not in _SMALL_CAP_SET)
    | _NIFTY_NEXT_50_CORE
)


def get_stock_cap_tier(symbol: str) -> str:
    """Classifies stock as LARGE, MID, SMALL, or MICRO based on SEBI canonical market-cap rules."""
    from market.instruments import canonical_symbol

    clean = canonical_symbol(symbol)
    if clean in _LARGE_CAP_SET:
        return "LARGE"
    if clean in _MID_CAP_SET:
        return "MID"
    if clean in _SMALL_CAP_SET:
        return "SMALL"
    if clean in _MICRO_CAP_SET:
        return "MICRO"
    return "MICRO" if clean in COMPANY_NAMES else "SMALL"


def get_stock_segment_profile(symbol: str) -> dict[str, Any]:
    """
    Unified multi-dimensional segment profile for any Indian equity, commodity, or currency:
      1. Asset & Exchange Segment (NSE, BSE, MCX, CDS)
      2. Market Capitalization Tier (LARGE, MID, SMALL, MICRO)
      3. F&O Eligibility (is_fo)
      4. Institutional Sector ID, Name, and Benchmark Index Symbol
      5. Official Industry Classification
      6. Data Authority Source
    """
    raw = symbol.strip().upper()
    clean = (
        raw.replace(".NS", "")
        .replace("NSE:", "")
        .replace("MCX:", "")
        .replace("CDS:", "")
        .replace("BSE:", "")
        .strip()
    )

    sec_id, sec_name = get_stock_sector(clean)

    # Determine Exchange & Asset Segment
    if raw.startswith("MCX:") or sec_id == "commodity":
        exchange = "MCX"
        segment_type = "COMMODITY_FUTURES"
    elif raw.startswith("CDS:") or sec_id == "currency":
        exchange = "CDS"
        segment_type = "CURRENCY_DERIVATIVES"
    elif raw.startswith("BSE:"):
        exchange = "BSE"
        segment_type = "EQUITY_CASH"
    else:
        exchange = "NSE"
        segment_type = "EQUITY_CASH"

    # F&O contract eligibility
    fno_set = set(THEMATIC_PRESETS.get("fno_universe", {}).get("symbols", []))
    is_fo = clean in fno_set or exchange in ("MCX", "CDS")

    # Sector benchmark index symbol
    sec_info = SECTOR_TAXONOMY.get(sec_id, {})
    sector_index = sec_info.get("index_symbol", "^CRSLDX")

    return {
        "symbol": clean,
        "full_symbol": f"{exchange}:{clean}" if not raw.startswith(f"{exchange}:") else raw,
        "company_name": get_stock_name(clean),
        "exchange": exchange,
        "segment_type": segment_type,
        "cap_tier": get_stock_cap_tier(clean),
        "is_fo": is_fo,
        "sector_id": sec_id,
        "sector_name": sec_name,
        "sector_index": sector_index,
        "industry": _STOCK_INDUSTRY.get(clean, sec_name),
        "classification_source": _STOCK_SECTOR_SOURCE.get(clean, "BROAD_MARKET_DEFAULT"),
    }


def get_stock_name(symbol: str) -> str:
    """Returns human-readable company name for symbol, or formatted symbol if unlisted."""
    clean = (
        symbol.upper()
        .replace(".NS", "")
        .replace("NSE:", "")
        .replace("MCX:", "")
        .replace("CDS:", "")
        .replace("BSE:", "")
        .strip()
    )
    return COMPANY_NAMES.get(clean, clean)


def resolve_sector_taxonomy(query: str) -> tuple[str, dict[str, Any]]:
    """
    Robust sector resolver mapping various names, symbols, or queries (e.g. 'IT', 'NIFTY IT', 'Bank', 'Metals', 'Auto')
    to (canonical_sector_id, sector_info).
    """
    if not query:
        return "banking", SECTOR_TAXONOMY["banking"]

    q = query.strip().lower().replace("nifty", "").replace("^", "").replace("_", " ").strip()

    # Exact or alias mapping
    alias_map = {
        "bank": "banking",
        "banking": "banking",
        "banknifty": "banking",
        "fin services": "banking",
        "financial services": "banking",
        "financials": "banking",
        "psu bank": "banking",
        "psubank": "banking",
        "capital markets": "capital_markets",
        "capital market": "capital_markets",
        "exchanges": "capital_markets",
        "wealth": "capital_markets",
        "broking": "capital_markets",
        "insurance": "insurance",
        "life insurance": "insurance",
        "general insurance": "insurance",
        "it": "it",
        "tech": "it",
        "technology": "it",
        "software": "it",
        "fintech": "fintech_internet",
        "fintech internet": "fintech_internet",
        "insurtech": "fintech_internet",
        "consumer tech": "fintech_internet",
        "auto": "auto",
        "automobile": "auto",
        "automobiles": "auto",
        "motor": "auto",
        "defence": "defence",
        "defense": "defence",
        "aerospace": "defence",
        "energy": "energy",
        "power": "energy",
        "oil": "energy",
        "gas": "energy",
        "metal": "metals",
        "metals": "metals",
        "mining": "metals",
        "pharma": "pharma",
        "healthcare": "pharma",
        "health": "pharma",
        "fmcg": "fmcg",
        "consumption": "fmcg",
        "retail": "fmcg",
        "infra": "infra",
        "infrastructure": "infra",
        "realty": "realty",
        "real estate": "realty",
        "housing": "realty",
        "capital goods": "infra",
        "chem": "chemicals",
        "chemical": "chemicals",
        "chemicals": "chemicals",
        "telecom": "telecom",
        "media": "telecom",
        "ports": "telecom",
        "logistics": "telecom",
        "railway": "railways",
        "railways": "railways",
        "rail": "railways",
        "wagon": "railways",
    }

    if q in alias_map and alias_map[q] in SECTOR_TAXONOMY:
        key = alias_map[q]
        return key, SECTOR_TAXONOMY[key]

    for k, info in SECTOR_TAXONOMY.items():
        if (
            k in q
            or q in k
            or q in info["name"].lower()
            or q in info.get("index_symbol", "").lower()
        ):
            return k, info

    return "banking", SECTOR_TAXONOMY["banking"]


def get_taxonomy_categories() -> list[dict[str, Any]]:
    """
    Returns all sector categories and thematic presets with their counts and icons.
    Useful for populating frontend dropdowns and cockpit selectors.
    """
    categories = []

    # 1. Thematic Presets
    for preset_id, info in THEMATIC_PRESETS.items():
        categories.append(
            {
                "id": preset_id,
                "name": info["name"],
                "description": info["description"],
                "type": "THEMATIC",
                "count": len(info["symbols"]) if info["symbols"] else "Dynamic",
                "icon": "⚡" if "Dynamic" in info["name"] else "🎯",
            }
        )

    # 2. Sector Categories
    for sec_id, info in SECTOR_TAXONOMY.items():
        categories.append(
            {
                "id": sec_id,
                "name": info["name"],
                "description": info["description"],
                "type": "SECTOR",
                "count": len(info["symbols"]),
                "icon": info.get("icon", "🏢"),
                "index_symbol": info.get("index_symbol", ""),
            }
        )

    # 3. Multi-Asset Categories (Commodities, ETFs, Currencies)
    categories.append(
        {
            "id": "commodities",
            "name": "🪙 MCX Commodities Futures",
            "description": "Gold, Silver, Crude Oil, Natural Gas, Base Metals continuous contracts",
            "type": "COMMODITY",
            "count": sum(len(g["symbols"]) for g in COMMODITY_TAXONOMY.values()),
            "icon": "🪙",
        }
    )
    categories.append(
        {
            "id": "etfs",
            "name": "📊 Leading Exchange Traded Funds (ETFs)",
            "description": "Index, Bullion, Sectoral and Global Tech ETFs",
            "type": "ETF",
            "count": sum(len(g["symbols"]) for g in ETF_TAXONOMY.values()),
            "icon": "📊",
        }
    )
    categories.append(
        {
            "id": "currencies",
            "name": "💱 Currency Derivatives (CDS)",
            "description": "RBI-approved Indian currency futures (USDINR, EURINR, GBPINR, JPYINR)",
            "type": "CURRENCY",
            "count": sum(len(g["symbols"]) for g in CURRENCY_TAXONOMY.values()),
            "icon": "💱",
        }
    )

    return categories


def resolve_dynamic_universe(
    universe: str,
    top_n_sectors: int = 3,
    max_stocks: int = 40,
    use_cache: bool = True,
) -> tuple[list[str], str]:
    """
    Market-Aware Universe Resolver:
    - If universe == "auto_market_aware": Inspects the JdK RRG Sector matrix,
      pulls stocks belonging to the 2-3 LEADING/IMPROVING sectors, and includes volume surge leaders.
    - If universe is a thematic preset: Returns its curated list.
    - If universe is a sector ID (e.g. "defence", "banking"): Returns that sector's symbols.
    - If universe is a comma-separated list of symbols: Parses them.

    Returns:
        tuple of (resolved_symbols_list, resolution_reason_text)
    """
    key = universe.lower().strip()

    # 1. Dynamic Auto Market-Aware Mode
    if key in ("auto_market_aware", "dynamic", "leading_sectors", "market_aware"):
        try:
            from analysis.sector_rotation import get_sector_rrg_matrix

            rrg = get_sector_rrg_matrix(use_cache=use_cache)
            # Find leading / improving sectors
            leading_ids = []
            improving_ids = []
            sector_id_map = {
                "BANK": "banking",
                "CAPITAL_MARKETS": "capital_markets",
                "FIN_SERV": "insurance",
                "IT": "it",
                "FINTECH": "fintech_internet",
                "AUTO": "auto",
                "PHARMA": "pharma",
                "FMCG": "fmcg",
                "METAL": "metals",
                "REALTY": "realty",
                "ENERGY": "energy",
                "INFRA": "infra",
                "PSU_BANK": "banking",
                "DEFENCE": "defence",
            }

            for pt in rrg:
                sec_raw = getattr(pt, "sector", "")
                quad = getattr(pt, "quadrant", "")
                sec_k = sector_id_map.get(sec_raw, sec_raw.lower())

                if quad == "LEADING" and sec_k in SECTOR_TAXONOMY:
                    if sec_k not in leading_ids:
                        leading_ids.append(sec_k)
                elif quad == "IMPROVING" and sec_k in SECTOR_TAXONOMY:
                    if sec_k not in improving_ids:
                        improving_ids.append(sec_k)

            target_sectors = (leading_ids + improving_ids)[:top_n_sectors]
            if not target_sectors:
                return (
                    [],
                    "Market-aware universe unavailable: no live leading or improving sector evidence.",
                )

            symbols_set = set()
            for s_id in target_sectors:
                symbols_set.update(SECTOR_TAXONOMY[s_id]["symbols"][:5])

            # Always include live Fyers Screener v3 movers (offline fallback to static preset)
            screener_surges: list[str] = []
            try:
                from market.fyers_screener_funnel import get_fyers_focus_targets

                screener_surges = get_fyers_focus_targets("intraday_movers", top_n=6)
            except Exception as _scr_err:
                logger.debug(
                    f"[universe] Screener focus lookup skipped in market-aware fallback: {_scr_err}"
                )
                screener_surges = []
            symbols_set.update(
                screener_surges[:6]
                if screener_surges
                else THEMATIC_PRESETS["volume_surges_rvol"]["symbols"][:4]
            )

            resolved = list(symbols_set)[:max_stocks]
            reason = f"Top-down routed to leading sectors ({', '.join([s.upper() for s in target_sectors])}) + Fyers screener leaders."
            return resolved, reason

        except Exception as e:
            logger.warning(f"[universe] Failed resolving market-aware universe: {e}")
            return (
                [],
                f"Market-aware universe unavailable: sector rotation data could not be verified ({e}).",
            )

    # Dynamic Fyers Screener v3 Focus shortcuts
    if key in ("fno_focus", "smart_fno_leaders", "screener_focus"):
        try:
            from market.fyers_screener_funnel import get_fyers_focus_targets

            live_focus = get_fyers_focus_targets("intraday_movers", top_n=min(35, max_stocks))
            if live_focus:
                return (
                    live_focus,
                    f"Fyers Screener v3 Focus Shortlist ({len(live_focus)} active F&O leaders)",
                )
        except Exception as e_foc:
            logger.debug(f"[universe] Screener focus preset fallback: {e_foc}")
        key = "fno_universe"

    # 2. Thematic Presets & Aliases
    preset_alias = {
        "commodity": "commodities",
        "commodities": "commodities",
        "mcx": "commodities",
        "etf": "etfs",
        "etfs": "etfs",
        "forex": "currencies",
        "currency": "currencies",
        "currencies": "currencies",
        "cds": "currencies",
        "index": "indices",
        "indices": "indices",
        "fno": "fno_universe",
        "fno_universe": "fno_universe",
        "derivatives": "fno_universe",
        "nifty_500": "nifty500",
        "nifty500": "nifty500",
        "microcap": "microcap250",
        "microcap250": "microcap250",
        "nifty_microcap": "microcap250",
        "nifty_microcap250": "microcap250",
        "microcap_250": "microcap250",
        "smallcap": "smallcap250",
        "smallcap250": "smallcap250",
        "nifty_smallcap": "smallcap250",
        "nifty_smallcap250": "smallcap250",
        "midcap": "midcap150",
        "midcap150": "midcap150",
        "nifty_midcap": "midcap150",
        "nifty_midcap150": "midcap150",
        "total_market": "nifty_total_market",
        "nifty_total_market": "nifty_total_market",
        "all_nse": "all_nse_liquid",
        "all_nse_liquid": "all_nse_liquid",
        "nse_all": "all_nse_liquid",
        "all_stocks": "all_equities_nse_bse",
        "all_equities": "all_equities_nse_bse",
        "all_nse_bse": "all_equities_nse_bse",
        "nse_bse": "all_equities_nse_bse",
        "bse": "bse500",
        "bse500": "bse500",
        "bse_500": "bse500",
        "bse_all": "bse500",
        "all_bse": "bse500",
        "bse_high_growth": "bse_high_growth",
        "bse_growth": "bse_high_growth",
        "bse_micro": "bse_high_growth",
        "bse_sme": "bse_high_growth",
        "nifty_50": "nifty50",
        "nifty50": "nifty50",
        "nifty": "nifty50",
    }
    canon_preset = preset_alias.get(key, key)
    if canon_preset in ("most_liquid_today", "volume_surges_rvol"):
        try:
            from market.fyers_screener_funnel import get_fyers_focus_targets

            bucket = "liquid_leaders" if canon_preset == "most_liquid_today" else "intraday_movers"
            live_list = get_fyers_focus_targets(bucket, top_n=min(35, max_stocks))
            if live_list:
                return (
                    live_list,
                    f"Live Fyers Screener v3 ({THEMATIC_PRESETS[canon_preset]['name']})",
                )
        except Exception as e_scr_p:
            logger.debug(f"[universe] Dynamic preset screener lookup skipped: {e_scr_p}")
    if canon_preset in THEMATIC_PRESETS:
        symbols = THEMATIC_PRESETS[canon_preset]["symbols"]
        return symbols, f"Thematic preset: {THEMATIC_PRESETS[canon_preset]['name']}"

    # 3. Sector Categories
    if key in SECTOR_TAXONOMY:
        symbols = SECTOR_TAXONOMY[key]["symbols"]
        return symbols, f"Sector watchlist: {SECTOR_TAXONOMY[key]['name']} ({len(symbols)} tickers)"

    # 4. Comma-separated or single symbol
    if "," in universe:
        syms = [s.strip().upper() for s in universe.split(",") if s.strip()]
        return syms, f"Custom watchlist ({len(syms)} tickers)"

    clean_u = (
        universe.upper()
        .replace(".NS", "")
        .replace("NSE:", "")
        .replace("MCX:", "")
        .replace("CDS:", "")
        .replace("BSE:", "")
        .strip()
    )
    if clean_u in _STOCK_TO_SECTOR:
        return [clean_u], f"Single ticker: {clean_u}"

    # Default fallback
    return THEMATIC_PRESETS["nifty50"]["symbols"][:max_stocks], "Default NIFTY 50 Universe"


# Canonical SSOT alias ensuring backwards and forwards compatibility
resolve_universe = resolve_dynamic_universe


def get_universe(universe: str, max_stocks: int = 500) -> list[str]:
    """Return list of symbols for a given universe or thematic preset."""
    symbols, _ = resolve_dynamic_universe(universe, max_stocks=max_stocks)
    return symbols


def normalize_symbol_exchange(symbol: str, exchange: str | None = None) -> tuple[str, str]:
    """
    Canonical Single Source of Truth (SSOT) for Indian market instrument resolution.

    Transforms any raw input (e.g. 'crudeoil', 'GOLD', 'MCX:SILVER', 'USDINR', 'SENSEX', 'NSE:RELIANCE')
    into a normalized (clean_symbol, canonical_exchange) tuple.
    """
    if not symbol:
        return "", (exchange or "NSE").upper().strip()

    sym = str(symbol).upper().strip()
    exch = (exchange or "NSE").upper().strip() if exchange else "NSE"

    if ":" in sym:
        prefix, clean_sym = sym.split(":", 1)
        exch = prefix.upper().strip()
        sym = clean_sym.upper().strip()
    elif exch == "NSE":
        from config.market_universes import (
            BSE_EQUITY_SYMBOLS,
            CDS_CURRENCY_SYMBOLS,
            CRYPTO_SYMBOLS,
            MCX_COMMODITY_SYMBOLS,
        )

        if sym in MCX_COMMODITY_SYMBOLS:
            exch = "MCX"
        elif sym in CDS_CURRENCY_SYMBOLS:
            exch = "CDS"
        elif sym in BSE_EQUITY_SYMBOLS:
            exch = "BSE"
        elif sym in CRYPTO_SYMBOLS:
            exch = "CRYPTO"

    clean_sym = sym.replace("_", "-")
    from market.instruments import canonical_symbol

    clean_sym = canonical_symbol(clean_sym)
    return clean_sym, exch
