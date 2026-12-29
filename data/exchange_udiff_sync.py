"""
data/exchange_udiff_sync.py
───────────────────────────
Authoritative daily NSE & BSE UDiFF Bhavcopy synchronizer into DuckDB Parquet lake.

Supports:
  * NSE UDiFF Cash Market Bhavcopy joined cleanly with ``sec_bhavdata_full``
    (``DELIV_QTY``, ``DELIV_PER``, ``ISIN``).
  * NSE UDiFF F&O Bhavcopy (futures + options, preserving ``official_close`` vs
    ``expiry_settlement_price`` on expiry dates).
  * BSE UDiFF CM & BSE UDiFF Derivatives (BFO) Bhavcopy.

Mandatory institutional data-integrity guards:
  * Strips ALL column header and string-field whitespace.
  * Parses missing/dash placeholders (``"-"``, ``"NA"``, ``"N/A"``, ``"null"``, ``""``)
    safely as SQL NULL / ``NaN``.
  * **NSE/BSE Archive Guard:** Validates internal ``TradDt`` / ``DATE1`` matches the
    requested trading date before accepting an HTTP-200 download; rejects/drops stale
    prior-session archives returned on holidays or pre-publication windows.
"""

from __future__ import annotations

import io
import logging
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Optional

import httpx
import numpy as np
import pandas as pd

from storage.market_lake import (
    DuckDBMarketLake,
    get_market_lake,
    session_regime_tag_for_date,
)

logger = logging.getLogger("data.exchange_udiff_sync")

_NULL_TOKENS = {"", "-", "--", "na", "n/a", "null", "none", "nan"}

NSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}

BSE_HEADERS = {
    "User-Agent": NSE_HEADERS["User-Agent"],
    "Accept": "text/csv,application/zip,*/*;q=0.8",
    "Referer": "https://www.bseindia.com/",
}


class ArchiveDateMismatchError(ValueError):
    """Raised when an exchange HTTP-200 archive belongs to a different session date."""


@dataclass
class UDiFFSyncResult:
    """Structured report for a single date synchronization run."""

    trade_date: str
    exchange: str
    segment: str
    status: str  # "OK", "STALE_ARCHIVE_REJECTED", "UNAVAILABLE", "EMPTY"
    rows_written: int = 0
    delivery_joined_rows: int = 0
    errors: list[str] = field(default_factory=list)


def _coerce_date(val: date | datetime | str) -> date:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    return pd.Timestamp(str(val).strip()).date()


def _parse_archive_date_series(series: pd.Series) -> pd.Series:
    """Parse mixed exchange date formats (`YYYY-MM-DD`, `DD-MMM-YYYY`, `YYYYMMDD`) to ISO strings."""
    cleaned = series.astype(str).str.strip()
    parsed = pd.Series(pd.NaT, index=series.index, dtype="datetime64[ns]")
    iso_mask = cleaned.str.match(r"^\d{4}-\d{2}-\d{2}$", na=False)
    if iso_mask.any():
        parsed.loc[iso_mask] = pd.to_datetime(
            cleaned.loc[iso_mask], format="%Y-%m-%d", errors="coerce"
        )
    ymd_mask = cleaned.str.match(r"^\d{8}$", na=False)
    if ymd_mask.any():
        parsed.loc[ymd_mask] = pd.to_datetime(
            cleaned.loc[ymd_mask], format="%Y%m%d", errors="coerce"
        )
    rem_mask = ~(iso_mask | ymd_mask)
    if rem_mask.any():
        parsed.loc[rem_mask] = pd.to_datetime(
            cleaned.loc[rem_mask], format="mixed", dayfirst=True, errors="coerce"
        )
    return parsed.dt.strftime("%Y-%m-%d").fillna("")


def _clean_csv_dataframe(raw_bytes: bytes, *, filename_hint: str = "") -> pd.DataFrame:
    """Extract CSV (plain or zipped) and strip ALL column headers & string cells.

    Rejects HTML/XML error pages served with HTTP 200 by exchange CDNs before tokenization.
    """
    payload = raw_bytes
    if raw_bytes[:2] == b"PK" or filename_hint.lower().endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
            target = csv_names[0] if csv_names else zf.namelist()[0]
            payload = zf.read(target)
    head = payload[:256].lstrip().lower()
    if head.startswith((b"<!doctype", b"<html", b"<head", b"<xml", b"<?xml")):
        raise ValueError(
            f"Exchange returned HTML/XML instead of CSV ({filename_hint}); archive not yet published or blocked"
        )

    df = pd.read_csv(io.BytesIO(payload), dtype=str, keep_default_na=False)
    df.columns = [str(c).strip() for c in df.columns]
    for col in df.columns:
        df[col] = df[col].astype(str).str.strip()
    return df


def _to_numeric_safe(series: pd.Series) -> pd.Series:
    """Convert exchange string numeric column (`'-'`, `'NA'`, commas) safely to float64."""
    cleaned = series.astype(str).str.strip().str.replace(",", "", regex=False)
    is_null = cleaned.str.lower().isin(_NULL_TOKENS)
    cleaned = cleaned.mask(is_null, np.nan)
    return pd.to_numeric(cleaned, errors="coerce").astype("float64")


def _validate_archive_date(
    df: pd.DataFrame,
    *,
    expected_date: date,
    candidate_cols: tuple[str, ...] = ("TradDt", "DATE1", "TIMESTAMP", "TRADING_DATE", "BizDt"),
    source_name: str,
) -> pd.DataFrame:
    """
    NSE/BSE Archive Guard: ensure internal archive date matches ``expected_date``.

    On market holidays or pre-publication windows, exchanges often respond HTTP 200
    with the *previous* trading day's file. Raises ``ArchiveDateMismatchError`` if
    matching-date rows are absent.
    """
    date_col = next((c for c in candidate_cols if c in df.columns), None)
    if date_col is None:
        raise ArchiveDateMismatchError(
            f"{source_name}: missing internal date column ({candidate_cols}); refusing unverified archive"
        )
    parsed_dates = _parse_archive_date_series(df[date_col])
    expected_iso = expected_date.isoformat()
    matched = df.loc[parsed_dates == expected_iso].copy()
    if matched.empty:
        observed = sorted({d for d in parsed_dates.unique() if d})[:5]
        raise ArchiveDateMismatchError(
            f"{source_name}: requested {expected_iso}, archive contains {observed}"
        )
    return matched.reset_index(drop=True)


def nse_udiff_cm_url(trade_date: date) -> str:
    return f"https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{trade_date:%Y%m%d}_F_0000.csv.zip"


def nse_sec_bhavdata_url(trade_date: date) -> str:
    return f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{trade_date:%d%m%Y}.csv"


def nse_udiff_fo_url(trade_date: date) -> str:
    return f"https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{trade_date:%Y%m%d}_F_0000.csv.zip"


def bse_udiff_cm_url(trade_date: date) -> str:
    return f"https://www.bseindia.com/download/BhavCopy/Equity/BhavCopy_BSE_CM_0_0_0_{trade_date:%Y%m%d}_F_0000.CSV"


def bse_udiff_fo_url(trade_date: date) -> str:
    return f"https://www.bseindia.com/download/BhavCopy/Derivative/BhavCopy_BSE_FO_0_0_0_{trade_date:%Y%m%d}_F_0000.CSV"


def parse_nse_udiff_cm_with_delivery(
    cm_bytes: bytes,
    sec_full_bytes: Optional[bytes],
    *,
    trade_date: date | datetime | str,
    cm_filename: str = "bhav.csv.zip",
    sec_filename: str = "sec_bhavdata_full.csv",
) -> pd.DataFrame:
    """
    Parse NSE UDiFF Cash Market Bhavcopy joined with ``sec_bhavdata_full``.

    Enforces internal ``TradDt`` / ``DATE1`` archive-date guard and strips whitespace.
    """
    expected = _coerce_date(trade_date)
    cm_raw = _clean_csv_dataframe(cm_bytes, filename_hint=cm_filename)
    cm = _validate_archive_date(
        cm_raw,
        expected_date=expected,
        candidate_cols=("TradDt", "BizDt", "DATE1"),
        source_name="NSE_UDIFF_CM",
    )

    sym_col = "TckrSymb" if "TckrSymb" in cm.columns else "SYMBOL"
    ser_col = "SctySrs" if "SctySrs" in cm.columns else "SERIES"
    out = pd.DataFrame(index=cm.index)
    out["ts"] = pd.Timestamp(expected)
    out["symbol"] = cm[sym_col].astype(str).str.upper().str.strip()
    out["series"] = cm[ser_col].astype(str).str.upper().str.strip() if ser_col in cm.columns else ""
    out["isin"] = cm["ISIN"].astype(str).str.strip() if "ISIN" in cm.columns else ""
    out["open"] = _to_numeric_safe(cm["OpnPric"])
    out["high"] = _to_numeric_safe(cm["HghPric"])
    out["low"] = _to_numeric_safe(cm["LwPric"])
    out["close"] = _to_numeric_safe(cm["ClsPric"])
    out["official_close"] = out["close"]
    out["prev_close"] = (
        _to_numeric_safe(cm["PrvsClsgPric"]) if "PrvsClsgPric" in cm.columns else np.nan
    )
    out["volume"] = _to_numeric_safe(cm["TtlTradgVol"]) if "TtlTradgVol" in cm.columns else 0.0
    out["turnover"] = _to_numeric_safe(cm["TtlTrfVal"]) if "TtlTrfVal" in cm.columns else np.nan
    out["trades"] = (
        _to_numeric_safe(cm["TtlNbOfTxsExctd"]) if "TtlNbOfTxsExctd" in cm.columns else np.nan
    )
    out["delivery_qty"] = np.nan
    out["delivery_pct"] = np.nan
    out["expiry_settlement_price"] = np.nan

    if sec_full_bytes:
        sec_raw = _clean_csv_dataframe(sec_full_bytes, filename_hint=sec_filename)
        sec = _validate_archive_date(
            sec_raw,
            expected_date=expected,
            candidate_cols=("DATE1", "TradDt"),
            source_name="NSE_SEC_BHAVDATA_FULL",
        )
        sec_join = pd.DataFrame(
            {
                "symbol": sec["SYMBOL"].astype(str).str.upper().str.strip(),
                "series": sec["SERIES"].astype(str).str.upper().str.strip()
                if "SERIES" in sec.columns
                else "",
                "delivery_qty": _to_numeric_safe(sec["DELIV_QTY"])
                if "DELIV_QTY" in sec.columns
                else np.nan,
                "delivery_pct": _to_numeric_safe(sec["DELIV_PER"])
                if "DELIV_PER" in sec.columns
                else np.nan,
            }
        ).drop_duplicates(subset=["symbol", "series"], keep="last")
        merged = out.merge(
            sec_join,
            on=["symbol", "series"],
            how="left",
            suffixes=("", "_sec"),
        )
        out["delivery_qty"] = merged["delivery_qty_sec"]
        out["delivery_pct"] = merged["delivery_pct_sec"]

    out = out.dropna(subset=["symbol", "close"]).reset_index(drop=True)
    return out


def parse_udiff_fo_bhavcopy(
    fo_bytes: bytes,
    *,
    trade_date: date | datetime | str,
    exchange: str = "NFO",
    filename_hint: str = "fo_bhav.csv.zip",
) -> pd.DataFrame:
    """
    Parse NSE or BSE UDiFF Derivatives Bhavcopy safely.

    Keeps ``official_close`` (``ClsPric``) distinct from ``expiry_settlement_price``
    (``SttlmPric`` when ``TradDt == XpryDt``, else ``NaN``).
    """
    expected = _coerce_date(trade_date)
    raw = _clean_csv_dataframe(fo_bytes, filename_hint=filename_hint)
    df = _validate_archive_date(
        raw,
        expected_date=expected,
        candidate_cols=("TradDt", "BizDt", "TIMESTAMP"),
        source_name=f"{exchange.upper()}_UDIFF_FO",
    )

    out = pd.DataFrame(index=df.index)
    out["ts"] = pd.Timestamp(expected)
    out["underlying"] = df["TckrSymb"].astype(str).str.upper().str.strip()
    out["expiry_date"] = (
        _parse_archive_date_series(df["XpryDt"])
        if "XpryDt" in df.columns
        else pd.Series([""] * len(df), index=df.index)
    )
    out["strike"] = _to_numeric_safe(df["StrkPric"]) if "StrkPric" in df.columns else 0.0
    out["strike"] = out["strike"].fillna(0.0)

    raw_opt = (
        df["OptnTp"].astype(str).str.upper().str.strip()
        if "OptnTp" in df.columns
        else pd.Series([""] * len(df))
    )
    opt_type = raw_opt.where(raw_opt.isin(["CE", "PE"]), "FUT")
    out["option_type"] = opt_type
    out["instrument"] = opt_type.map(lambda o: "OPT" if o in ("CE", "PE") else "FUT")
    out["exchange"] = exchange.upper().strip()

    # Build canonical symbol using FinInstrmNm or constructed descriptor
    if "FinInstrmNm" in df.columns and df["FinInstrmNm"].str.len().gt(0).all():
        out["symbol"] = df["FinInstrmNm"].astype(str).str.upper().str.strip()
    else:
        exp_tags = out["expiry_date"].str.replace("-", "", regex=False)
        out["symbol"] = [
            f"{u}_{e}_FUT"
            if ot == "FUT"
            else f"{u}_{e}_{int(s) if float(s).is_integer() else s}{ot}"
            for u, e, s, ot in zip(out["underlying"], exp_tags, out["strike"], out["option_type"])
        ]

    out["open"] = _to_numeric_safe(df["OpnPric"])
    out["high"] = _to_numeric_safe(df["HghPric"])
    out["low"] = _to_numeric_safe(df["LwPric"])
    raw_close = _to_numeric_safe(df["ClsPric"])
    settlement = _to_numeric_safe(df["SttlmPric"]) if "SttlmPric" in df.columns else np.nan
    out["settlement_price"] = settlement
    # Populate expiry_settlement_price strictly on contract expiry session; keep distinct from official_close
    is_exp_day = out["expiry_date"] == expected.isoformat()
    out["expiry_settlement_price"] = np.where(is_exp_day, settlement, np.nan)

    # BSE UDiFF populates ClsPric/SttlmPric with underlying spot on option expiry day (e.g. SENSEX 83367.37
    # when option high=168.95). Detect spot-in-close unambiguously and substitute LastPric or exact intrinsic payoff.
    is_bfo_opt = (out["exchange"] == "BFO") & (out["instrument"] == "OPT") & is_exp_day
    spot_in_close = (
        is_bfo_opt & (out["high"] > 0) & (raw_close > out["high"] * 2.0) & (out["strike"] > 0)
    )
    if spot_in_close.any():
        intrinsic = np.where(
            out["option_type"] == "CE",
            np.maximum(0.0, raw_close - out["strike"]),
            np.maximum(0.0, out["strike"] - raw_close),
        )
        if "LastPric" in df.columns:
            last_px = _to_numeric_safe(df["LastPric"])
            use_last = (
                spot_in_close & last_px.notna() & (last_px >= 0.0) & (last_px <= out["high"] * 1.1)
            )
            fixed_close = np.where(use_last, last_px, np.where(spot_in_close, intrinsic, raw_close))
        else:
            fixed_close = np.where(spot_in_close, intrinsic, raw_close)
        out["close"] = pd.Series(fixed_close, index=df.index, dtype=float)
    else:
        out["close"] = raw_close
    out["official_close"] = out["close"]
    out["volume"] = _to_numeric_safe(df["TtlTradgVol"]) if "TtlTradgVol" in df.columns else 0.0
    out["oi"] = _to_numeric_safe(df["OpnIntrst"]) if "OpnIntrst" in df.columns else np.nan
    out["chg_in_oi"] = (
        _to_numeric_safe(df["ChngInOpnIntrst"]) if "ChngInOpnIntrst" in df.columns else np.nan
    )
    out = out.dropna(subset=["underlying", "close"]).reset_index(drop=True)
    return out


def parse_bse_udiff_cm(
    cm_bytes: bytes,
    *,
    trade_date: date | datetime | str,
    filename_hint: str = "bse_cm.csv",
) -> pd.DataFrame:
    """Parse BSE UDiFF Cash Market Bhavcopy with strict TradDt archive guard."""
    expected = _coerce_date(trade_date)
    raw = _clean_csv_dataframe(cm_bytes, filename_hint=filename_hint)
    df = _validate_archive_date(
        raw,
        expected_date=expected,
        candidate_cols=("TradDt", "BizDt", "DATE1"),
        source_name="BSE_UDIFF_CM",
    )
    sym_col = "TckrSymb" if "TckrSymb" in df.columns else "SC_NAME"
    out = pd.DataFrame(index=df.index)
    out["ts"] = pd.Timestamp(expected)
    out["symbol"] = df[sym_col].astype(str).str.upper().str.strip()
    out["isin"] = df["ISIN"].astype(str).str.strip() if "ISIN" in df.columns else ""
    out["series"] = (
        df["SctySrs"].astype(str).str.upper().str.strip() if "SctySrs" in df.columns else ""
    )
    out["open"] = _to_numeric_safe(df["OpnPric"])
    out["high"] = _to_numeric_safe(df["HghPric"])
    out["low"] = _to_numeric_safe(df["LwPric"])
    out["close"] = _to_numeric_safe(df["ClsPric"])
    out["official_close"] = out["close"]
    out["volume"] = _to_numeric_safe(df["TtlTradgVol"]) if "TtlTradgVol" in df.columns else 0.0
    out["turnover"] = _to_numeric_safe(df["TtlTrfVal"]) if "TtlTrfVal" in df.columns else np.nan
    out["expiry_settlement_price"] = np.nan
    return out.dropna(subset=["symbol", "close"]).reset_index(drop=True)


class ExchangeUDiFFSync:
    """Downloads, validates, joins, and stores NSE/BSE UDiFF Bhavcopies into DuckDBMarketLake."""

    def __init__(
        self,
        *,
        lake: Optional[DuckDBMarketLake] = None,
        timeout_sec: float = 20.0,
        downloader: Optional[Any] = None,
    ) -> None:
        self._lake = lake
        self.timeout_sec = timeout_sec
        self._downloader = downloader

    def _get_lake(self) -> DuckDBMarketLake:
        if self._lake is None:
            self._lake = get_market_lake()
        return self._lake

    def _fetch_bytes(
        self, url: str, headers: dict[str, str], *, warmup_url: Optional[str] = None
    ) -> bytes:
        if self._downloader is not None:
            return self._downloader(url, headers)
        with httpx.Client(
            headers=headers, timeout=self.timeout_sec, follow_redirects=True
        ) as client:
            if warmup_url:
                try:
                    client.get(warmup_url)
                except httpx.HTTPError as exc:
                    logger.debug("[UDiFFSync] Warmup request skipped for %s: %s", warmup_url, exc)
            resp = client.get(url)
            resp.raise_for_status()
            ctype = str(resp.headers.get("content-type") or "").lower()
            content = resp.content
            head = content[:256].lstrip().lower()
            if "text/html" in ctype or head.startswith((b"<!doctype", b"<html", b"<head")):
                raise ValueError(f"Exchange returned HTML error page for {url}")
            return content

    def _persist_udiff_metadata_parquet(
        self,
        df: pd.DataFrame,
        *,
        dataset: str,
        exchange: str,
        instrument: str,
    ) -> int:
        if df is None or df.empty:
            return 0
        lake = self._get_lake()
        work = df.copy()
        work["ts"] = pd.to_datetime(work["ts"]).dt.tz_localize(None)
        work["session_regime_tag"] = [session_regime_tag_for_date(t) for t in work["ts"]]
        seq = lake._next_seq()
        work["ingest_seq"] = seq
        work["_y"] = work["ts"].dt.year
        work["_m"] = work["ts"].dt.month
        written = 0
        for (yr, mo), chunk in work.groupby(["_y", "_m"], sort=True):
            out_chunk = chunk.drop(columns=["_y", "_m"]).reset_index(drop=True)
            part_dir = (
                lake.base_dir
                / dataset
                / f"exchange={exchange.upper()}"
                / f"instrument={instrument.upper()}"
                / f"year={int(yr):04d}"
                / f"month={int(mo):02d}"
            )
            lake._atomic_write_parquet(out_chunk, part_dir / f"part-{seq}.parquet")
            written += len(out_chunk)
        return written

    def sync_nse_cm(
        self,
        trade_date: date | datetime | str,
        *,
        include_sec_full: bool = True,
    ) -> UDiFFSyncResult:
        td = _coerce_date(trade_date)
        res = UDiFFSyncResult(
            trade_date=td.isoformat(), exchange="NSE", segment="CM", status="EMPTY"
        )
        try:
            cm_bytes = self._fetch_bytes(
                nse_udiff_cm_url(td),
                NSE_HEADERS,
                warmup_url="https://www.nseindia.com/all-reports",
            )
            sec_bytes: Optional[bytes] = None
            if include_sec_full:
                try:
                    sec_bytes = self._fetch_bytes(nse_sec_bhavdata_url(td), NSE_HEADERS)
                except ArchiveDateMismatchError:
                    raise
                except Exception as exc_sec:
                    logger.warning(
                        "[UDiFFSync] sec_bhavdata_full unavailable for %s (continuing CM): %s",
                        td,
                        exc_sec,
                    )

            parsed = parse_nse_udiff_cm_with_delivery(cm_bytes, sec_bytes, trade_date=td)
            if parsed.empty:
                return res

            lake = self._get_lake()
            rows = lake.upsert_bars_batch(
                parsed,
                exchange="NSE",
                instrument="EQ",
                interval="day",
                provider="nse_udiff_cm",
                dataset="ohlcv",
            )
            self._persist_udiff_metadata_parquet(
                parsed,
                dataset="udiff_cm",
                exchange="NSE",
                instrument="EQ",
            )
            res.status = "OK"
            res.rows_written = rows
            res.delivery_joined_rows = int(parsed["delivery_pct"].notna().sum())
            return res
        except ArchiveDateMismatchError as exc:
            logger.warning("[UDiFFSync] NSE Archive Guard rejected %s: %s", td, exc)
            res.status = "STALE_ARCHIVE_REJECTED"
            res.errors.append(str(exc))
            return res
        except Exception as exc:
            logger.warning("[UDiFFSync] NSE CM sync failed for %s: %s", td, exc)
            res.status = "UNAVAILABLE"
            res.errors.append(str(exc))
            return res

    def sync_nse_fo(self, trade_date: date | datetime | str) -> UDiFFSyncResult:
        td = _coerce_date(trade_date)
        res = UDiFFSyncResult(
            trade_date=td.isoformat(), exchange="NFO", segment="FO", status="EMPTY"
        )
        try:
            fo_bytes = self._fetch_bytes(
                nse_udiff_fo_url(td),
                NSE_HEADERS,
                warmup_url="https://www.nseindia.com/all-reports-derivatives",
            )
            parsed = parse_udiff_fo_bhavcopy(fo_bytes, trade_date=td, exchange="NFO")
            if parsed.empty:
                return res
            lake = self._get_lake()
            total = 0
            for inst in ("OPT", "FUT"):
                sub = parsed.loc[parsed["instrument"] == inst].copy()
                if sub.empty:
                    continue
                total += lake.upsert_bars_batch(
                    sub,
                    exchange="NFO",
                    instrument=inst,
                    interval="day",
                    provider="nse_udiff_fo",
                    dataset="ohlcv",
                )
                self._persist_udiff_metadata_parquet(
                    sub,
                    dataset="udiff_fo",
                    exchange="NFO",
                    instrument=inst,
                )
            res.status = "OK"
            res.rows_written = total
            return res
        except ArchiveDateMismatchError as exc:
            logger.warning("[UDiFFSync] NSE F&O Archive Guard rejected %s: %s", td, exc)
            res.status = "STALE_ARCHIVE_REJECTED"
            res.errors.append(str(exc))
            return res
        except Exception as exc:
            logger.warning(
                "[UDiFFSync] NSE F&O UDiFF unavailable for %s (%s); trying official fo{DDMMYYYY}.zip fallback",
                td,
                exc,
            )
            res.errors.append(str(exc))
            try:
                from data.nse_fo_mkt_fallback import nse_fo_mkt_zip_url, parse_nse_fo_mkt_zip

                fb_bytes = self._fetch_bytes(
                    nse_fo_mkt_zip_url(td),
                    NSE_HEADERS,
                    warmup_url="https://www.nseindia.com/all-reports-derivatives",
                )
                fb_parsed = parse_nse_fo_mkt_zip(fb_bytes, trade_date=td)
                if not fb_parsed.empty:
                    lake = self._get_lake()
                    total = 0
                    for inst in ("OPT", "FUT"):
                        sub = fb_parsed.loc[fb_parsed["instrument"] == inst].copy()
                        if sub.empty:
                            continue
                        total += lake.upsert_bars_batch(
                            sub,
                            exchange="NFO",
                            instrument=inst,
                            interval="day",
                            provider="nse_fo_mkt_fallback",
                            dataset="ohlcv",
                        )
                        self._persist_udiff_metadata_parquet(
                            sub,
                            dataset="udiff_fo",
                            exchange="NFO",
                            instrument=inst,
                        )
                    res.status = "OK_FALLBACK"
                    res.rows_written = total
                    return res
            except Exception as fb_exc:
                res.errors.append(f"fallback_failed: {fb_exc}")
            res.status = "UNAVAILABLE"
            return res

    def sync_bse_cm(self, trade_date: date | datetime | str) -> UDiFFSyncResult:
        td = _coerce_date(trade_date)
        res = UDiFFSyncResult(
            trade_date=td.isoformat(), exchange="BSE", segment="CM", status="EMPTY"
        )
        try:
            cm_bytes = self._fetch_bytes(bse_udiff_cm_url(td), BSE_HEADERS)
            parsed = parse_bse_udiff_cm(cm_bytes, trade_date=td)
            if parsed.empty:
                return res
            lake = self._get_lake()
            rows = lake.upsert_bars_batch(
                parsed,
                exchange="BSE",
                instrument="EQ",
                interval="day",
                provider="bse_udiff_cm",
                dataset="ohlcv",
            )
            self._persist_udiff_metadata_parquet(
                parsed,
                dataset="udiff_cm",
                exchange="BSE",
                instrument="EQ",
            )
            res.status = "OK"
            res.rows_written = rows
            return res
        except ArchiveDateMismatchError as exc:
            logger.warning("[UDiFFSync] BSE CM Archive Guard rejected %s: %s", td, exc)
            res.status = "STALE_ARCHIVE_REJECTED"
            res.errors.append(str(exc))
            return res
        except Exception as exc:
            logger.warning("[UDiFFSync] BSE CM sync failed for %s: %s", td, exc)
            res.status = "UNAVAILABLE"
            res.errors.append(str(exc))
            return res

    def sync_bse_fo(self, trade_date: date | datetime | str) -> UDiFFSyncResult:
        td = _coerce_date(trade_date)
        res = UDiFFSyncResult(
            trade_date=td.isoformat(), exchange="BFO", segment="FO", status="EMPTY"
        )
        try:
            fo_bytes = self._fetch_bytes(bse_udiff_fo_url(td), BSE_HEADERS)
            parsed = parse_udiff_fo_bhavcopy(
                fo_bytes,
                trade_date=td,
                exchange="BFO",
                filename_hint="bse_fo.csv",
            )
            if parsed.empty:
                return res
            lake = self._get_lake()
            total = 0
            for inst in ("OPT", "FUT"):
                sub = parsed.loc[parsed["instrument"] == inst].copy()
                if sub.empty:
                    continue
                total += lake.upsert_bars_batch(
                    sub,
                    exchange="BFO",
                    instrument=inst,
                    interval="day",
                    provider="bse_udiff_fo",
                    dataset="ohlcv",
                )
                self._persist_udiff_metadata_parquet(
                    sub,
                    dataset="udiff_fo",
                    exchange="BFO",
                    instrument=inst,
                )
            res.status = "OK"
            res.rows_written = total
            return res
        except ArchiveDateMismatchError as exc:
            logger.warning("[UDiFFSync] BSE F&O Archive Guard rejected %s: %s", td, exc)
            res.status = "STALE_ARCHIVE_REJECTED"
            res.errors.append(str(exc))
            return res
        except Exception as exc:
            logger.warning("[UDiFFSync] BSE F&O sync failed for %s: %s", td, exc)
            res.status = "UNAVAILABLE"
            res.errors.append(str(exc))
            return res

    def sync_all(self, trade_date: date | datetime | str) -> dict[str, UDiFFSyncResult]:
        return {
            "nse_cm": self.sync_nse_cm(trade_date),
            "nse_fo": self.sync_nse_fo(trade_date),
            "bse_cm": self.sync_bse_cm(trade_date),
            "bse_fo": self.sync_bse_fo(trade_date),
        }

    def get_existing_dates(self, dataset: str, exchange: str) -> set[str]:
        """Return ISO dates already present in the given UDiFF Parquet dataset/exchange."""
        import pyarrow.parquet as pq

        lake = self._get_lake()
        ex_dir = lake.base_dir / dataset / f"exchange={exchange.upper()}"
        if not ex_dir.exists():
            return set()
        found: set[str] = set()
        for pf in sorted(ex_dir.rglob("*.parquet"), key=lambda f: f.stat().st_mtime, reverse=True)[
            :20
        ]:
            try:
                if "ts" not in pq.read_schema(pf).names:
                    continue
                tbl = pq.read_table(pf, columns=["ts"])
                for val in tbl["ts"].unique().to_pylist():
                    if val is None:
                        continue
                    found.add(
                        val.strftime("%Y-%m-%d") if hasattr(val, "strftime") else str(val)[:10]
                    )
            except Exception as exc:
                logger.debug("[UDiFFSync] Date scan skipped for %s: %s", pf.name, exc)
        return found

    def sync_missing_recent_dates(
        self,
        *,
        lookback_trading_days: int = 5,
        as_of: date | datetime | None = None,
    ) -> dict[str, dict[str, UDiFFSyncResult]]:
        """Backfill missing recent trading dates across NSE/BSE CM & FO without redownloading."""
        from datetime import timedelta

        from config.constants import IST
        from market.calendar import is_trading_day

        end_d = (
            as_of.date()
            if isinstance(as_of, datetime)
            else (as_of if isinstance(as_of, date) else datetime.now(IST).date())
        )
        targets: list[date] = []
        cur = end_d
        for _ in range(max(1, lookback_trading_days) * 3):
            if is_trading_day(cur, exchange="NSE"):
                targets.append(cur)
                if len(targets) >= max(1, lookback_trading_days):
                    break
            cur -= timedelta(days=1)
        targets.reverse()

        existing = {
            "nse_cm": self.get_existing_dates("udiff_cm", "NSE"),
            "bse_cm": self.get_existing_dates("udiff_cm", "BSE"),
            "nse_fo": self.get_existing_dates("udiff_fo", "NFO"),
            "bse_fo": self.get_existing_dates("udiff_fo", "BFO"),
        }
        report: dict[str, dict[str, UDiFFSyncResult]] = {}
        for td in targets:
            iso = td.isoformat()
            day_res: dict[str, UDiFFSyncResult] = {}
            if iso not in existing["nse_cm"]:
                day_res["nse_cm"] = self.sync_nse_cm(td)
            if iso not in existing["nse_fo"]:
                day_res["nse_fo"] = self.sync_nse_fo(td)
            if iso not in existing["bse_cm"]:
                day_res["bse_cm"] = self.sync_bse_cm(td)
            if iso not in existing["bse_fo"]:
                day_res["bse_fo"] = self.sync_bse_fo(td)
            if day_res:
                report[iso] = day_res
        return report
