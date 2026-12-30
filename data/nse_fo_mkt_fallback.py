"""data/nse_fo_mkt_fallback.py — Official NSE F&O daily mkt zip fallback parser.

On monthly expiry days (e.g. Tuesday 29 Dec 2026), NSE routinely delays publishing
``BhavCopy_NSE_FO_0_0_0_{YYYYMMDD}_F_0000.csv.zip`` past 20:00 IST while publishing
the authoritative ``archives/fo/mkt/fo{DDMMYYYY}.zip`` bundle at ~16:45 IST
(containing ``fo_{DDMMYYYY}.csv`` futures and ``op{DDMMYYYY}.csv`` options).

This module parses that official NSE zip into the exact canonical schema used by
``data/exchange_udiff_sync.py`` while keeping provenance strictly tagged as
``nse_fo_mkt_fallback`` (never disguised as ``nse_udiff_fo``).
"""

from __future__ import annotations

import io
import zipfile
from datetime import date, datetime

import numpy as np
import pandas as pd


def nse_fo_mkt_zip_url(trade_date: date) -> str:
    """Return official NSE F&O market-summary archive URL for ``trade_date``."""
    return f"https://nsearchives.nseindia.com/archives/fo/mkt/fo{trade_date:%d%m%Y}.zip"


def _read_clean_csv(raw_bytes: bytes) -> pd.DataFrame:
    head = raw_bytes[:256].lstrip().lower()
    if head.startswith((b"<!doctype", b"<html", b"<?xml")):
        raise ValueError("Rejected HTML/XML error payload instead of NSE CSV")
    df = pd.read_csv(io.BytesIO(raw_bytes), dtype=str, keep_default_na=False)
    df.columns = [str(c).strip() for c in df.columns]
    for col in df.select_dtypes(include=["object", "string"]).columns:
        df[col] = df[col].astype(str).str.strip()
    return df


def _to_num(series: pd.Series) -> pd.Series:
    cleaned = series.astype(str).str.strip().str.replace(",", "", regex=False)
    cleaned = cleaned.mask(
        cleaned.str.lower().isin({"", "-", "--", "na", "n/a", "null", "none", "nan"}), np.nan
    )
    return pd.to_numeric(cleaned, errors="coerce").astype("float64")


def _parse_exp_dates(series: pd.Series) -> pd.Series:
    parsed = pd.to_datetime(series.astype(str).str.strip(), format="%d/%m/%Y", errors="coerce")
    return parsed.dt.strftime("%Y-%m-%d").fillna("")


def parse_nse_fo_mkt_zip(
    zip_bytes: bytes,
    *,
    trade_date: date | datetime,
) -> pd.DataFrame:
    """Parse ``fo_{DDMMYYYY}.csv`` and ``op{DDMMYYYY}.csv`` inside NSE's ``fo{DDMMYYYY}.zip``.

    Strictly validates the expected ``DDMMYYYY`` member names exist inside the zip so
    stale prior-session archives are rejected.
    """
    expected = trade_date.date() if isinstance(trade_date, datetime) else trade_date
    dtag = expected.strftime("%d%m%Y")
    fut_name = f"fo_{dtag}.csv"
    opt_name = f"op{dtag}.csv"

    frames: list[pd.DataFrame] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        # NSE zips can carry duplicate member names (e.g. a small summary fo_DDMMYYYY.csv
        # alongside the full contract table); always select the largest entry per filename.
        by_lower: dict[str, zipfile.ZipInfo] = {}
        for zi in zf.infolist():
            key = zi.filename.lower().rsplit("/", 1)[-1]
            if key not in by_lower or zi.file_size > by_lower[key].file_size:
                by_lower[key] = zi
        if fut_name in by_lower:
            raw_fut = _read_clean_csv(zf.read(by_lower[fut_name]))
            if {"INSTRUMENT", "SYMBOL", "EXP_DATE", "CLOSE_PRICE"}.issubset(raw_fut.columns):
                f = pd.DataFrame(index=raw_fut.index)
                f["ts"] = pd.Timestamp(expected)
                f["underlying"] = raw_fut["SYMBOL"].astype(str).str.upper().str.strip()
                f["expiry_date"] = _parse_exp_dates(raw_fut["EXP_DATE"])
                f["strike"] = 0.0
                f["option_type"] = "FUT"
                f["instrument"] = "FUT"
                f["exchange"] = "NFO"
                f["symbol"] = [
                    f"{u}_{e.replace('-', '')}_FUT"
                    for u, e in zip(f["underlying"], f["expiry_date"])
                ]
                f["open"] = (
                    _to_num(raw_fut["OPEN_PRICE"]) if "OPEN_PRICE" in raw_fut.columns else np.nan
                )
                f["high"] = (
                    _to_num(raw_fut["HI_PRICE"]) if "HI_PRICE" in raw_fut.columns else np.nan
                )
                f["low"] = _to_num(raw_fut["LO_PRICE"]) if "LO_PRICE" in raw_fut.columns else np.nan
                f["close"] = _to_num(raw_fut["CLOSE_PRICE"])
                f["official_close"] = f["close"]
                f["settlement_price"] = np.nan
                f["expiry_settlement_price"] = np.nan
                f["volume"] = _to_num(raw_fut["TRD_QTY"]) if "TRD_QTY" in raw_fut.columns else 0.0
                oi_col = next((c for c in raw_fut.columns if c.startswith("OPEN_INT")), None)
                f["oi"] = _to_num(raw_fut[oi_col]) if oi_col else np.nan
                f["chg_in_oi"] = np.nan
                frames.append(f)

        if opt_name in by_lower:
            raw_opt = _read_clean_csv(zf.read(by_lower[opt_name]))
            if {"SYMBOL", "EXP_DATE", "STR_PRICE", "OPT_TYPE", "CLOSE_PRICE"}.issubset(
                raw_opt.columns
            ):
                o = pd.DataFrame(index=raw_opt.index)
                o["ts"] = pd.Timestamp(expected)
                o["underlying"] = raw_opt["SYMBOL"].astype(str).str.upper().str.strip()
                o["expiry_date"] = _parse_exp_dates(raw_opt["EXP_DATE"])
                o["strike"] = _to_num(raw_opt["STR_PRICE"]).fillna(0.0)
                o["option_type"] = raw_opt["OPT_TYPE"].astype(str).str.upper().str.strip()
                o = o.loc[o["option_type"].isin(["CE", "PE"])].copy()
                raw_opt = raw_opt.loc[o.index]
                o["instrument"] = "OPT"
                o["exchange"] = "NFO"
                o["symbol"] = [
                    f"{u}_{e.replace('-', '')}_{int(s) if float(s).is_integer() else s}{ot}"
                    for u, e, s, ot in zip(
                        o["underlying"], o["expiry_date"], o["strike"], o["option_type"]
                    )
                ]
                o["open"] = (
                    _to_num(raw_opt["OPEN_PRICE"]) if "OPEN_PRICE" in raw_opt.columns else np.nan
                )
                o["high"] = (
                    _to_num(raw_opt["HI_PRICE"]) if "HI_PRICE" in raw_opt.columns else np.nan
                )
                o["low"] = _to_num(raw_opt["LO_PRICE"]) if "LO_PRICE" in raw_opt.columns else np.nan
                o["close"] = _to_num(raw_opt["CLOSE_PRICE"])
                o["official_close"] = o["close"]
                o["settlement_price"] = np.nan
                o["expiry_settlement_price"] = np.nan
                o["volume"] = _to_num(raw_opt["TRD_QTY"]) if "TRD_QTY" in raw_opt.columns else 0.0
                oi_col = next((c for c in raw_opt.columns if c.startswith("OPEN_INT")), None)
                o["oi"] = _to_num(raw_opt[oi_col]) if oi_col else np.nan
                o["chg_in_oi"] = np.nan
                frames.append(o)

    if not frames:
        raise ValueError(
            f"NSE_FO_MKT_FALLBACK: expected {fut_name}/{opt_name} missing inside fo{dtag}.zip"
        )
    out = pd.concat(frames, ignore_index=True)
    return out.dropna(subset=["underlying", "close"]).reset_index(drop=True)
