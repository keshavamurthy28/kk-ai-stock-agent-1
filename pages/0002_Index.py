from __future__ import annotations

import base64
from datetime import date, datetime, time as dt_time, timedelta
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import pytz
import requests
from scipy.stats import norm
import streamlit as st
import yfinance as yf
from utils.market_helpers import (
    compute_adx as _compute_adx,
    fetch_nse_json_direct as _fetch_nse_json_direct,
    five_min_bucket as _five_min_bucket,
    format_expiry_label as _format_expiry_label,
)

st.set_page_config(
    page_title="Nifty Options Layman Guide | Expert AI & Greeks Terminal",
    layout="wide",
)

IST_ZONE = ZoneInfo("Asia/Kolkata")
ist = pytz.timezone("Asia/Kolkata")
now_ist = datetime.now(ist)
current_time = now_ist.time()
is_market_open = (
    now_ist.weekday() < 5
    and dt_time(9, 15) <= current_time <= dt_time(15, 30)
)

PAGE_KEY = "0002_Index"
ADVANCE_ALERT_POINTS = 40.0
MIN_ROOM_TO_FENCE_PTS = 8.0
MIN_CONVICTION_SCORE = 28
MIN_TREND_ADX = 15.0
SHOCK_ATR_MULT = 2.0
STRETCH_ATR_MULT = 2.2
LOT_SIZE = 65
AUTO_RECORD_SECONDS = 300
TRACKER_CSV_PATH = Path("data/market_tracker_log.csv")

TRACKER_COLUMNS = [
    "recorded_at_ist",
    "bucket_ist",
    "page",
    "category",
    "symbol",
    "ltp",
    "change_pct",
    "pcr",
    "max_pain",
    "verdict",
    "strike",
    "opt_type",
    "entry",
    "sl",
    "t1",
    "t2",
    "source",
]


def _next_weekday_on_or_after(start_date: date, target_weekday: int) -> date:
    return start_date + timedelta(days=(target_weekday - start_date.weekday()) % 7)


def _last_weekday_of_month(year: int, month: int, target_weekday: int) -> date:
    next_month_first = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last_day = next_month_first - timedelta(days=1)
    return last_day - timedelta(days=(last_day.weekday() - target_weekday) % 7)


@st.cache_data(ttl=300)
def get_active_nifty_expiries(today_iso: str) -> list[dict]:
    today_date = date.fromisoformat(today_iso)
    candidate_map: dict[date, bool] = {}
    cursor = _next_weekday_on_or_after(today_date, 1)
    for _ in range(8):
        last_tue = _last_weekday_of_month(cursor.year, cursor.month, 1)
        candidate_map[cursor] = candidate_map.get(cursor, False) or (cursor == last_tue)
        candidate_map[last_tue] = True
        cursor += timedelta(days=7)
    for m_offset in range(1, 13):
        yr = today_date.year + (today_date.month - 1 + m_offset) // 12
        mo = (today_date.month - 1 + m_offset) % 12 + 1
        last_tue = _last_weekday_of_month(yr, mo, 1)
        if last_tue >= today_date:
            candidate_map[last_tue] = True
    return [
        {"date": d, "iso": d.isoformat(), "label": _format_expiry_label(d, today_date, is_monthly=candidate_map[d])}
        for d in sorted(d for d in candidate_map.keys() if d >= today_date)[:12]
    ]


def _effective_dte_days(dte_days: int, dt_ist: datetime | None = None) -> float:
    ref_dt = dt_ist or datetime.now(IST_ZONE)
    expiry_close_today = ref_dt.replace(hour=15, minute=30, second=0, microsecond=0)
    if dte_days <= 0:
        return max(max((expiry_close_today - ref_dt).total_seconds(), 900.0) / 86400.0, 0.04)
    if ref_dt.time() < dt_time(9, 15):
        intraday_frac = 1.0
    elif ref_dt.time() >= dt_time(15, 30):
        intraday_frac = 0.0
    else:
        intraday_frac = min(max((expiry_close_today - ref_dt).total_seconds(), 0.0) / (6.25 * 3600.0), 1.0)
    return max(float(dte_days - 1) + intraday_frac, 0.15)


def compute_bs_greeks(spot: float, strike: float, dte_days: int, opt_type: str, iv_pct: float = 16.0, rate: float = 0.065) -> dict[str, float]:
    opt = (opt_type or "CE").upper() if (opt_type or "CE").upper() in ("CE", "PE") else "CE"
    sigma = max(float(iv_pct) / 100.0, 0.08)
    t_years = _effective_dte_days(dte_days) / 365.0
    sqrt_t = math.sqrt(t_years)
    if spot <= 0 or strike <= 0:
        return {"price": 80.0, "delta": 0.5 if opt == "CE" else -0.5, "gamma": 0.0, "vega": 0.0, "theta_day": 0.0}
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t_years) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    disc = math.exp(-rate * t_years)
    pdf_d1 = float(norm.pdf(d1))
    gamma = pdf_d1 / (spot * sigma * sqrt_t)
    vega = (spot * pdf_d1 * sqrt_t) / 100.0  # per 1% IV change
    if opt == "CE":
        price = spot * float(norm.cdf(d1)) - strike * disc * float(norm.cdf(d2))
        delta = float(norm.cdf(d1))
        theta_annual = -(spot * pdf_d1 * sigma) / (2.0 * sqrt_t) - rate * strike * disc * float(norm.cdf(d2))
    else:
        price = strike * disc * float(norm.cdf(-d2)) - spot * float(norm.cdf(-d1))
        delta = float(norm.cdf(d1) - 1.0)
        theta_annual = -(spot * pdf_d1 * sigma) / (2.0 * sqrt_t) + rate * strike * disc * float(norm.cdf(-d2))
    theta_per_day = float(theta_annual / 365.0) * (1.35 if dte_days == 0 else 1.0)
    return {
        "price": round(max(float(price), 1.5), 2),
        "delta": round(delta, 3),
        "gamma": round(gamma, 5),
        "vega": round(vega, 2),
        "theta_day": round(theta_per_day, 2),
    }


def _analyze_institutional_structure(df: pd.DataFrame, spot_ltp: float) -> dict[str, Any]:
    recent = df.tail(30).copy()
    swing_high = float(recent["High"].iloc[:-2].max())
    swing_low = float(recent["Low"].iloc[:-2].min())
    fib_range = max(swing_high - swing_low, 1.0)
    fib_50 = swing_high - 0.50 * fib_range
    fib_618 = swing_high - 0.618 * fib_range
    fvg_bias = "NONE"
    for idx in range(len(recent) - 4, len(recent) - 1):
        if idx >= 1:
            if float(recent["High"].iloc[idx + 1]) < float(recent["Low"].iloc[idx - 1]) and spot_ltp <= float(recent["Low"].iloc[idx - 1]):
                fvg_bias = "BEARISH_FVG"
            elif float(recent["Low"].iloc[idx + 1]) > float(recent["High"].iloc[idx - 1]) and spot_ltp >= float(recent["High"].iloc[idx - 1]):
                fvg_bias = "BULLISH_FVG"
    ema50_now = float(df["EMA50"].iloc[-1])
    bos_status = "RANGE"
    if spot_ltp < swing_low or (spot_ltp < fib_618 and spot_ltp < ema50_now):
        bos_status = "BEARISH_BOS"
    elif spot_ltp > swing_high or (spot_ltp > fib_50 and spot_ltp > ema50_now):
        bos_status = "BULLISH_BOS"
    return {"SwingHigh": round(swing_high, 2), "SwingLow": round(swing_low, 2), "Fib618": round(fib_618, 2), "FVG": fvg_bias, "BOS": bos_status}


def _evaluate_session_guardrail(dt_ist: datetime, dte: int, adx_now: float = 20.0, abs_score: int = 0, bos_status: str = "RANGE") -> tuple[bool, str]:
    t = dt_ist.time()
    if dt_ist.weekday() >= 5 or t < dt_time(9, 15) or t > dt_time(15, 30):
        return False, "Outside market hours (09:15–15:30 IST)."
    if dt_time(9, 15) <= t < dt_time(9, 20):
        return False, "Opening 5-min noise window (09:15–09:20 IST)."
    if dt_time(11, 45) <= t <= dt_time(13, 15):
        if adx_now >= 20.0 or abs_score >= 42 or bos_status in ("BEARISH_BOS", "BULLISH_BOS"):
            return True, f"Midday Momentum/BOS Active (ADX {adx_now:.1f}, {bos_status})."
        return False, f"Midday low-ADX chop (11:45–13:15 IST, ADX {adx_now:.1f} < 20)."
    if dte == 0 and t >= dt_time(14, 30):
        return False, "Expiry-day late window (after 14:30 IST): heavy theta & gamma risk."
    return True, "Favorable trading window."


def parse_pasted_kite_option_chain(raw_text: str, spot_ltp: float, dte_days: int, iv_pct: float) -> dict | None:
    if not raw_text or len(raw_text.strip()) < 20:
        return None
    clean_text = raw_text.replace(",", "")
    row_pattern = re.compile(
        r"([+-]?\d+(?:\.\d+)?)%\s+(\d+(?:\.\d+)?)\s+([+-]?\d+(?:\.\d+)?)%\s+(\d+(?:\.\d+)?)\s+(2\d{4})\s+(\d+(?:\.\d+)?)\s+([+-]?\d+(?:\.\d+)?)%\s+(\d+(?:\.\d+)?)\s+([+-]?\d+(?:\.\d+)?)%"
    )
    matches = row_pattern.findall(clean_text)
    if not matches:
        return None
    chain_rows, total_ce_oi, total_pe_oi = [], 0.0, 0.0
    for m in matches:
        strike = float(m[4])
        if not (15000 <= strike <= 35000 and int(strike) % 50 == 0):
            continue
        ce_oi_l, pe_oi_l = float(m[1]), float(m[7])
        total_ce_oi += ce_oi_l * 100000.0
        total_pe_oi += pe_oi_l * 100000.0
        chain_rows.append({
            "strike": strike, "ce_oi": ce_oi_l * 100000.0, "pe_oi": pe_oi_l * 100000.0,
            "ce_ltp": float(m[3]), "pe_ltp": float(m[5]), "ce_pchange": float(m[2]),
            "pe_pchange": float(m[6]), "ce_oi_chg_pct": float(m[0]), "pe_oi_chg_pct": float(m[8]),
        })
    if not chain_rows:
        return None
    dedup = {r["strike"]: r for r in chain_rows}
    sorted_rows = [dedup[k] for k in sorted(dedup.keys())]
    pcr_match = re.search(r"PCR\s*[:\n\s]+(\d+(?:\.\d+)?)", clean_text, re.IGNORECASE)
    pcr = float(pcr_match.group(1)) if pcr_match else (round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else 1.0)
    mp_match = re.search(r"Max\s*Pain\s*[:\n\s]+(2\d{4})", clean_text, re.IGNORECASE)
    max_pain_strike = float(mp_match.group(1)) if mp_match else float(round(spot_ltp / 50) * 50)
    atm_row = min(sorted_rows, key=lambda r: abs(r["strike"] - spot_ltp))
    atm_int = int(round(atm_row["strike"]))
    enriched_rows = []
    for r in sorted_rows:
        ce_g = compute_bs_greeks(spot_ltp, r["strike"], dte_days, "CE", iv_pct=iv_pct)
        pe_g = compute_bs_greeks(spot_ltp, r["strike"], dte_days, "PE", iv_pct=iv_pct)
        enriched_rows.append({
            "Call OI Chg %": round(r["ce_oi_chg_pct"], 2), "OI (in lakhs)": round(r["ce_oi"] / 100000.0, 2),
            "CE Δ": ce_g["delta"], "CE Θ/d": ce_g["theta_day"], "Call Chg %": round(r["ce_pchange"], 2),
            "Call LTP": round(r["ce_ltp"], 2), "Strike": int(round(r["strike"])), "Put LTP": round(r["pe_ltp"], 2),
            "Put Chg %": round(r["pe_pchange"], 2), "PE Δ": pe_g["delta"], "PE Θ/d": pe_g["theta_day"],
            "Put OI (in lakhs)": round(r["pe_oi"] / 100000.0, 2), "Put OI Chg %": round(r["pe_oi_chg_pct"], 2),
            "Is_ATM": int(round(r["strike"])) == atm_int,
        })
    atm_ce_g = compute_bs_greeks(spot_ltp, float(atm_int), dte_days, "CE", iv_pct=iv_pct)
    atm_pe_g = compute_bs_greeks(spot_ltp, float(atm_int), dte_days, "PE", iv_pct=iv_pct)
    return {
        "ExpiryUsed": "Pasted Kite Web Chain", "PCR": pcr, "MaxPain": max_pain_strike, "ATMStrike": atm_int,
        "CE_LTP": atm_row["ce_ltp"] if atm_row["ce_ltp"] > 0 else atm_ce_g["price"],
        "PE_LTP": atm_row["pe_ltp"] if atm_row["pe_ltp"] > 0 else atm_pe_g["price"],
        "CE_Delta": atm_ce_g["delta"], "CE_Gamma": atm_ce_g["gamma"], "CE_Vega": atm_ce_g["vega"], "CE_Theta": atm_ce_g["theta_day"],
        "PE_Delta": atm_pe_g["delta"], "PE_Gamma": atm_pe_g["gamma"], "PE_Vega": atm_pe_g["vega"], "PE_Theta": atm_pe_g["theta_day"],
        "IsLive": True, "ChainDF": pd.DataFrame(enriched_rows),
    }


def _get_kite_credentials() -> tuple[str, str, str, str]:
    sec = {}
    try:
        if "kite" in st.secrets:
            sec = dict(st.secrets["kite"])
    except Exception:
        sec = {}
    return (
        (st.session_state.get("kite_api_key") or sec.get("api_key") or os.getenv("KITE_API_KEY", "")).strip(),
        (st.session_state.get("kite_access_token") or sec.get("access_token") or os.getenv("KITE_ACCESS_TOKEN", "")).strip(),
        (st.session_state.get("kite_api_secret") or sec.get("api_secret") or os.getenv("KITE_API_SECRET", "")).strip(),
        (st.session_state.get("kite_request_token") or sec.get("request_token") or os.getenv("KITE_REQUEST_TOKEN", "")).strip(),
    )


def get_kite_client() -> tuple[Any, str | None, dict | None]:
    try:
        from kiteconnect import KiteConnect
    except ImportError:
        return None, None, None
    api_key, access_token, api_secret, request_token = _get_kite_credentials()
    if not api_key:
        return None, None, None
    kite = KiteConnect(api_key=api_key)
    if access_token:
        kite.set_access_token(access_token)
        try:
            return kite, None, kite.profile()
        except Exception as exc:
            return None, f"Kite session invalid/expired ({exc}).", None
    if api_secret and request_token:
        try:
            session_data = kite.generate_session(request_token, api_secret=api_secret)
            new_token = session_data.get("access_token", "")
            if new_token:
                st.session_state["kite_access_token"] = new_token
                kite.set_access_token(new_token)
                return kite, None, kite.profile()
        except Exception as exc:
            return None, f"Kite token exchange failed: {exc}", None
    return None, "Kite API Key found, but Access Token is missing.", None


@st.cache_data(ttl=8)
def fetch_kite_spot_ltp(api_key: str, access_token: str) -> float | None:
    if not api_key or not access_token:
        return None
    try:
        from kiteconnect import KiteConnect
        kite = KiteConnect(api_key=api_key)
        kite.set_access_token(access_token)
        val = kite.ltp(["NSE:NIFTY 50"]).get("NSE:NIFTY 50", {}).get("last_price")
        return float(val) if val is not None else None
    except Exception:
        return None


@st.cache_data(ttl=10)
def fetch_live_nse_option_chain(spot_ltp: float, expiry_iso: str, dte_days: int, iv_pct: float):
    oc_data = _fetch_nse_json_direct()
    timestamp = datetime.now(IST_ZONE).strftime("%H:%M:%S IST")
    if not oc_data:
        try:
            from nsepython import nse_optionchain_scalar as _fn
            oc_data, _, timestamp, _ = _fn("NIFTY")
        except Exception:
            return None
    if not isinstance(oc_data, dict):
        return None
    try:
        records = oc_data.get("records", {}).get("data", [])
        expiries = oc_data.get("records", {}).get("expiryDates", [])
        if not records or not expiries:
            return None
        target_dt = date.fromisoformat(expiry_iso)
        parsed_exps = []
        for exp_str in expiries:
            for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d"):
                try:
                    parsed_exps.append((datetime.strptime(str(exp_str), fmt).date(), str(exp_str)))
                    break
                except ValueError:
                    continue
        if parsed_exps:
            parsed_exps.sort(key=lambda x: x[0])
            future_exps = [item for item in parsed_exps if item[0] >= target_dt]
            target_expiry = future_exps[0][1] if future_exps else parsed_exps[-1][1]
        else:
            target_expiry = expiries[0]

        chain_rows, total_ce_oi, total_pe_oi = [], 0.0, 0.0
        for item in records:
            if item.get("expiryDate") != target_expiry or item.get("strikePrice") is None:
                continue
            ce, pe = item.get("CE") or {}, item.get("PE") or {}
            ce_oi, pe_oi = float(ce.get("openInterest", 0) or 0), float(pe.get("openInterest", 0) or 0)
            total_ce_oi += ce_oi
            total_pe_oi += pe_oi
            chain_rows.append({
                "strike": float(item["strikePrice"]), "ce_oi": ce_oi, "pe_oi": pe_oi,
                "ce_ltp": float(ce.get("lastPrice", 0) or 0), "pe_ltp": float(pe.get("lastPrice", 0) or 0),
                "ce_pchange": float(ce.get("pChange", 0) or 0), "pe_pchange": float(pe.get("pChange", 0) or 0),
                "ce_oi_chg_pct": float(ce.get("pchangeinOpenInterest", 0) or 0),
                "pe_oi_chg_pct": float(pe.get("pchangeinOpenInterest", 0) or 0),
            })
        if not chain_rows:
            return None

        pcr = round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else 1.0
        min_pain = float("inf")
        max_pain_strike = round(spot_ltp / 50) * 50
        for pin_row in chain_rows:
            pin = pin_row["strike"]
            pain = sum((pin - r["strike"]) * r["pe_oi"] if pin > r["strike"] else (r["strike"] - pin) * r["ce_oi"] if pin < r["strike"] else 0.0 for r in chain_rows)
            if pain < min_pain:
                min_pain = pain
                max_pain_strike = pin

        atm_row = min(chain_rows, key=lambda r: abs(r["strike"] - spot_ltp))
        atm_int = int(round(atm_row["strike"]))
        enriched_rows = []
        for r in sorted(chain_rows, key=lambda x: x["strike"]):
            if abs(r["strike"] - spot_ltp) > 500:
                continue
            ce_g = compute_bs_greeks(spot_ltp, r["strike"], dte_days, "CE", iv_pct=iv_pct)
            pe_g = compute_bs_greeks(spot_ltp, r["strike"], dte_days, "PE", iv_pct=iv_pct)
            enriched_rows.append({
                "Call OI Chg %": round(r["ce_oi_chg_pct"], 2), "OI (in lakhs)": round(r["ce_oi"] / 100000.0, 2),
                "CE Δ": ce_g["delta"], "CE Θ/d": ce_g["theta_day"], "Call Chg %": round(r["ce_pchange"], 2),
                "Call LTP": round(r["ce_ltp"], 2), "Strike": int(round(r["strike"])), "Put LTP": round(r["pe_ltp"], 2),
                "Put Chg %": round(r["pe_pchange"], 2), "PE Δ": pe_g["delta"], "PE Θ/d": pe_g["theta_day"],
                "Put OI (in lakhs)": round(r["pe_oi"] / 100000.0, 2), "Put OI Chg %": round(r["pe_oi_chg_pct"], 2),
                "Is_ATM": int(round(r["strike"])) == atm_int,
            })
        atm_ce_g = compute_bs_greeks(spot_ltp, float(atm_int), dte_days, "CE", iv_pct=iv_pct)
        atm_pe_g = compute_bs_greeks(spot_ltp, float(atm_int), dte_days, "PE", iv_pct=iv_pct)
        return {
            "ExpiryUsed": target_expiry, "NSETime": timestamp, "PCR": pcr, "MaxPain": float(max_pain_strike),
            "ATMStrike": atm_int, "CE_LTP": atm_row["ce_ltp"] if atm_row["ce_ltp"] > 0 else atm_ce_g["price"],
            "PE_LTP": atm_row["pe_ltp"] if atm_row["pe_ltp"] > 0 else atm_pe_g["price"],
            "CE_Delta": atm_ce_g["delta"], "CE_Gamma": atm_ce_g["gamma"], "CE_Vega": atm_ce_g["vega"], "CE_Theta": atm_ce_g["theta_day"],
            "PE_Delta": atm_pe_g["delta"], "PE_Gamma": atm_pe_g["gamma"], "PE_Vega": atm_pe_g["vega"], "PE_Theta": atm_pe_g["theta_day"],
            "IsLive": True, "ChainDF": pd.DataFrame(enriched_rows),
        }
    except Exception:
        return None


def _load_tracker_df() -> pd.DataFrame:
    if "market_tracker_df" in st.session_state and isinstance(st.session_state["market_tracker_df"], pd.DataFrame):
        df = st.session_state["market_tracker_df"].copy()
    elif TRACKER_CSV_PATH.exists():
        df = pd.read_csv(TRACKER_CSV_PATH)
    else:
        df = pd.DataFrame(columns=TRACKER_COLUMNS)
    for col in TRACKER_COLUMNS:
        if col not in df.columns:
            df[col] = None
    return df[TRACKER_COLUMNS]


def _sync_tracker_to_github(df: pd.DataFrame, commit_msg: str) -> bool:
    try:
        token = st.secrets.get("GITHUB_TOKEN")
        repo = st.secrets.get("GITHUB_REPO", "keshavamurthy28/kk-ai-stock-agent-1")
        branch = st.secrets.get("GITHUB_BRANCH", "main")
        gh_path = st.secrets.get("GITHUB_TRACKER_PATH", "data/market_tracker_log.csv")
    except Exception:
        return False
    if not token:
        return False
    url = f"https://api.github.com/repos/{repo}/contents/{gh_path}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    sha = None
    get_res = requests.get(url, headers=headers, params={"ref": branch}, timeout=10)
    if get_res.status_code == 200:
        sha = get_res.json().get("sha")
    encoded = base64.b64encode(df.to_csv(index=False).encode("utf-8")).decode("utf-8")
    payload: dict[str, Any] = {"message": commit_msg, "content": encoded, "branch": branch}
    if sha:
        payload["sha"] = sha
    put_res = requests.put(url, headers=headers, json=payload, timeout=15)
    return put_res.status_code in (200, 201)


def _sync_index_to_profit_analyser(intel_data: dict, is_actionable_buy: bool, entry_p: float, sl_p: float, t1_p: float, t2_p: float, qty: int, bucket: str, log_to_ledger: bool) -> None:
    picks_store = st.session_state.setdefault("live_scanner_picks", {})
    if is_actionable_buy and intel_data["OptType"] in ("CE", "PE"):
        contract_sym = f"NIFTY_{intel_data['Strike']}_{intel_data['OptType']}"
        picks_store["Index Options Layman Guide"] = [{
            "symbol": contract_sym, "side": "BUY", "entry": float(entry_p), "sl": float(sl_p),
            "t1": float(t1_p), "t2": float(t2_p), "qty": int(qty), "expiry": intel_data["Expiry"],
            "notes": f"{intel_data['Verdict']} | Δ {intel_data['ActiveDelta']:+.2f} | Θ/lot ₹{intel_data['ActiveThetaPerLot']:+.0f}/d",
        }]
        if log_to_ledger:
            trades = st.session_state.setdefault("profit_analyser_trades", [])
            trade_id = f"{PAGE_KEY}_{bucket}_{contract_sym}"
            if trade_id not in {t.get("trade_id") for t in trades if isinstance(t, dict)}:
                trades.append({
                    "trade_id": trade_id, "recorded_at_ist": datetime.now(IST_ZONE).strftime("%Y-%m-%d %H:%M:%S"),
                    "bucket_ist": bucket, "source_page": PAGE_KEY, "symbol": contract_sym, "side": "BUY",
                    "qty": int(qty), "entry": float(entry_p), "sl": float(sl_p), "t1": float(t1_p), "t2": float(t2_p),
                    "delta": float(intel_data["ActiveDelta"]), "theta_per_lot_day": float(intel_data["ActiveThetaPerLot"]),
                    "spot": float(intel_data["Spot"]), "pcr": float(intel_data["PCR"]), "max_pain": float(intel_data["MaxPain"]),
                    "status": "AUTO_TRACKED",
                })
    else:
        picks_store["Index Options Layman Guide"] = []


def auto_record_index_snapshot(intel_data: dict, is_actionable_buy: bool, entry_p: float, sl_p: float, t1_p: float, t2_p: float, qty: int, force_outside_hours: bool = False, log_to_profit_analyser: bool = True) -> tuple[bool, str]:
    now_z = datetime.now(IST_ZONE)
    bucket = _five_min_bucket(now_z)
    market_open_now = now_z.weekday() < 5 and dt_time(9, 15) <= now_z.time() <= dt_time(15, 30)
    if not force_outside_hours and not market_open_now:
        return False, f"Market closed (09:15–15:30 IST). Current IST: {now_z:%H:%M:%S}. No market-hours write."
    symbol_tag = f"NIFTY_{intel_data['Strike']}_{intel_data['OptType']}"
    df = _load_tracker_df()
    duplicate = ((df["bucket_ist"] == bucket) & (df["page"] == PAGE_KEY) & (df["symbol"] == symbol_tag)).any()
    _sync_index_to_profit_analyser(intel_data, is_actionable_buy, entry_p, sl_p, t1_p, t2_p, qty, bucket, log_to_profit_analyser)
    if duplicate:
        return False, f"Already recorded `{symbol_tag}` for `{bucket} IST`."
    new_row = pd.DataFrame([{
        "recorded_at_ist": now_z.strftime("%Y-%m-%d %H:%M:%S"), "bucket_ist": bucket, "page": PAGE_KEY,
        "category": "Index & Options", "symbol": symbol_tag, "ltp": float(intel_data["Spot"]),
        "change_pct": float(intel_data["Change"]), "pcr": float(intel_data["PCR"]), "max_pain": float(intel_data["MaxPain"]),
        "verdict": intel_data["Verdict"], "strike": int(intel_data["Strike"]), "opt_type": intel_data["OptType"],
        "entry": float(entry_p), "sl": float(sl_p), "t1": float(t1_p), "t2": float(t2_p), "source": intel_data["OCSource"],
    }], columns=TRACKER_COLUMNS)
    updated = pd.concat([df, new_row], ignore_index=True)
    TRACKER_CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    updated.to_csv(TRACKER_CSV_PATH, index=False)
    st.session_state["market_tracker_df"] = updated
    synced_gh = _sync_tracker_to_github(updated, commit_msg=f"Auto-track {PAGE_KEY} | {symbol_tag} @ {bucket} IST")
    return True, f"Recorded `{symbol_tag}` for `{bucket} IST` to Tracker & Profit Analyser{' + GitHub CSV' if synced_gh else ''}."


active_expiries = get_active_nifty_expiries(now_ist.date().isoformat())
expiry_labels = [item["label"] for item in active_expiries]
label_to_iso = {item["label"]: item["iso"] for item in active_expiries}

with st.sidebar:
    st.header("🆓 Free Option Chain Sync")
    api_key_in, access_token_in, api_secret_in, req_token_in = _get_kite_credentials()
    kite_client, kite_auth_err, kite_profile = get_kite_client()
    if st.session_state.get("pasted_kite_chain_text", "").strip():
        st.success("Using Pasted Kite Web Option Chain (Free)")
    elif kite_client is not None and kite_profile is not None:
        st.success(f"Kite Connected ({kite_profile.get('user_name', '')})")
    else:
        st.info("100% Free Mode: Auto-fetching NSE India Option Chain + Copy-Paste Kite Web Chain supported.")

    with st.expander("Optional: Paid Kite API Token", expanded=False):
        k_api = st.text_input("Kite API Key", value=api_key_in, type="password")
        k_tok = st.text_input("Kite Access Token", value=access_token_in, type="password")
        k_sec = st.text_input("API Secret (optional)", value=api_secret_in, type="password")
        k_req = st.text_input("Request Token (optional)", value=req_token_in, type="password")
        if st.button("Save Kite Credentials", use_container_width=True):
            st.session_state["kite_api_key"] = k_api.strip()
            st.session_state["kite_access_token"] = k_tok.strip()
            st.session_state["kite_api_secret"] = k_sec.strip()
            st.session_state["kite_request_token"] = k_req.strip()
            st.cache_data.clear()
            st.rerun()

    st.divider()
    st.header("🛡️ AI Guardrails & Auto-Log")
    allow_est_sizing = st.toggle("Allow Est. Prem. Sizing", value=True)
    enforce_session_gate = st.toggle("Enforce Timing Guardrail", value=True)
    log_to_pa = st.toggle("Push to Profit Analyser", value=True)
    force_outside = st.checkbox("Test recording outside market hours", value=False)

head_col1, head_col2 = st.columns([2.7, 1.5])
with head_col1:
    st.title("⚡ Nifty Options Top Action, Greeks & Expiry Guide")
    st.markdown(
        "Expert **SMC BOS/FVG + Intraday VWAP/EMA + Global Macro + Live OI Guardrail** NIFTY 50 options guide "
        "with **free NSE sync / Kite Web copy-paste**, **Delta/Theta sizing**, and **real-time bounce protection**."
    )

with head_col2:
    st.markdown("<br>", unsafe_allow_html=True)
    r_col1, r_col2, r_col3 = st.columns([1.2, 0.9, 0.9])
    with r_col1:
        if st.button("🔄 Refresh Now", type="primary", use_container_width=True):
            st.cache_data.clear()
            st.toast("Refreshing Nifty, SMC & Option Chain...", icon="⚡")
            st.rerun()
    with r_col2:
        live_stream = st.toggle("Live (10s)", value=False)
    with r_col3:
        auto_refresh = st.toggle("Auto (10s)", value=False)
    market_badge = "🟢 Market Open" if is_market_open else "🟡 Market Closed"
    st.caption(f"{market_badge} • **{now_ist.strftime('%I:%M:%S %p IST')}**")

st.markdown("---")

col_c1, col_c2, col_c3, col_c4, col_c5 = st.columns([1.8, 1.3, 1.2, 1.2, 1.2])
with col_c1:
    expiry_choice = st.selectbox("📅 Expiry Date", expiry_labels, index=0)
with col_c2:
    lot_multiplier = st.selectbox(f"📦 Selected Lots (1 Lot = {LOT_SIZE})", [f"1 Lot ({LOT_SIZE} Qty)", f"2 Lots ({LOT_SIZE * 2} Qty)", f"4 Lots ({LOT_SIZE * 4} Qty)", f"8 Lots ({LOT_SIZE * 8} Qty)"], index=0)
with col_c3:
    profit_goal_rs = st.number_input("🎯 Profit Target (₹)", min_value=500, max_value=100000, value=5000, step=500)
with col_c4:
    expected_pt_gain = st.number_input("📈 Expected Prem. Pt Gain", min_value=1.0, max_value=500.0, value=15.0, step=1.0)
with col_c5:
    timeframe_choice = st.selectbox("⏱️ Chart Speed", ["5m (Quick Scalp)", "15m (Intraday)", "1h (Broader Move)"], index=0)

ltp_col1, ltp_col2 = st.columns([1.8, 1.5])
with ltp_col1:
    use_exact_ltp = st.checkbox("🎯 Apply Exact Option LTP from My Screen (₹0 — off = use NSE/Pasted/BS)", value=False)
with ltp_col2:
    exact_ltp_input = st.number_input("Exact Option LTP (₹)", min_value=0.05, max_value=5000.0, value=108.00, step=0.05)

with st.expander("📋 Paste Free Kite Web Option Chain Text (Ctrl+A → Ctrl+C from Kite) or Screenshot", expanded=False):
    pasted_chain_text = st.text_area("Paste Kite Option Chain text here", value=st.session_state.get("pasted_kite_chain_text", ""), height=110, key="kite_chain_paste_box")
    p_col1, p_col2 = st.columns([1, 1])
    with p_col1:
        if st.button("✅ Apply Pasted Option Chain", use_container_width=True):
            st.session_state["pasted_kite_chain_text"] = pasted_chain_text
            st.rerun()
    with p_col2:
        if st.button("🗑️ Clear Pasted Chain (Use Auto NSE)", use_container_width=True):
            st.session_state["pasted_kite_chain_text"] = ""
            st.rerun()

selected_expiry_iso = label_to_iso[expiry_choice]
days_to_expiry = max(0, (date.fromisoformat(selected_expiry_iso) - now_ist.date()).days)
selected_qty = {f"1 Lot ({LOT_SIZE} Qty)": LOT_SIZE, f"2 Lots ({LOT_SIZE * 2} Qty)": LOT_SIZE * 2, f"4 Lots ({LOT_SIZE * 4} Qty)": LOT_SIZE * 4, f"8 Lots ({LOT_SIZE * 8} Qty)": LOT_SIZE * 8}[lot_multiplier]
period_val, interval_val = {"5m (Quick Scalp)": ("2d", "5m"), "15m (Intraday)": ("5d", "15m"), "1h (Broader Move)": ("1mo", "1h")}[timeframe_choice]


def build_kite_style_reference_chain(spot_ltp: float, dte: int, iv_pct: float):
    atm = int(round(spot_ltp / 50) * 50)
    rows = []
    for k in [atm + offset * 50 for offset in range(-8, 12)]:
        ce_g = compute_bs_greeks(spot_ltp, float(k), dte, "CE", iv_pct=iv_pct)
        pe_g = compute_bs_greeks(spot_ltp, float(k), dte, "PE", iv_pct=iv_pct)
        rows.append({
            "Call OI Chg %": round(45.0 - abs(k - (atm + 100)) * 0.15, 2),
            "OI (in lakhs)": round(max(0.15, 180.0 * np.exp(-abs(k - (atm + 250)) / 350.0)), 2),
            "CE Δ": ce_g["delta"], "CE Θ/d": ce_g["theta_day"],
            "Call Chg %": round(-12.5 - ((k - atm) / 50.0) * 2.1, 2), "Call LTP": ce_g["price"],
            "Strike": k, "Put LTP": pe_g["price"], "Put Chg %": round(14.2 - ((k - atm) / 50.0) * 1.5, 2),
            "PE Δ": pe_g["delta"], "PE Θ/d": pe_g["theta_day"],
            "Put OI (in lakhs)": round(max(0.15, 180.0 * np.exp(-abs(k - (atm - 250)) / 350.0)), 2),
            "Put OI Chg %": round(38.0 - abs(k - (atm - 100)) * 0.15, 2),
            "Is_ATM": k == atm,
        })
    return pd.DataFrame(rows)


@st.cache_data(ttl=120)
def fetch_global_macro_bias() -> dict[str, Any]:
    tickers = {"SP500": "^GSPC", "NASDAQ": "^IXIC", "USDINR": "USDINR=X", "VIX": "^INDIAVIX"}
    changes: dict[str, float] = {}
    for label, sym in tickers.items():
        try:
            h = yf.Ticker(sym).history(period="5d", interval="1d", auto_adjust=True)
            if h is not None and len(h) >= 2:
                prev_c, curr_c = float(h["Close"].iloc[-2]), float(h["Close"].iloc[-1])
                changes[label] = round(((curr_c - prev_c) / prev_c) * 100.0, 2) if prev_c > 0 else 0.0
            else:
                changes[label] = 0.0
        except Exception:
            changes[label] = 0.0
    macro_score = 0
    notes = []
    if changes["SP500"] >= 0.4 and changes["NASDAQ"] >= 0.4:
        macro_score += 8
        notes.append(f"US Green (S&P {changes['SP500']:+.2f}%)")
    elif changes["SP500"] <= -0.4 and changes["NASDAQ"] <= -0.4:
        macro_score -= 8
        notes.append(f"US Red (S&P {changes['SP500']:+.2f}%)")
    if changes["USDINR"] >= 0.35:
        macro_score -= 4
        notes.append(f"INR Weak ({changes['USDINR']:+.2f}%)")
    elif changes["USDINR"] <= -0.25:
        macro_score += 4
    return {"macro_score": macro_score, "changes": changes, "summary": " | ".join(notes) or "Global Neutral"}


@st.cache_data(ttl=8)
def fetch_predictive_nifty_engine(expiry_label: str, expiry_iso: str, dte: int, period: str, interval: str, kite_api_key: str, kite_access_token: str, pasted_chain_raw: str):
    nifty = yf.Ticker("^NSEI")
    vix = yf.Ticker("^INDIAVIX")
    df = nifty.history(period=period, interval=interval, auto_adjust=True)
    df_1h = nifty.history(period="1mo", interval="1h", auto_adjust=True)
    df_1d = nifty.history(period="5d", interval="1d", auto_adjust=True)
    df_vix = vix.history(period="2d", interval="1d", auto_adjust=True)
    if df is None or df.empty or len(df) < 35:
        return None

    kite_spot = fetch_kite_spot_ltp(kite_api_key, kite_access_token)
    spot_ltp = float(kite_spot) if kite_spot is not None else float(df["Close"].iloc[-1])
    prev_day_close = float(df_1d["Close"].iloc[-2]) if (df_1d is not None and len(df_1d) >= 2) else float(df["Close"].iloc[-2])
    spot_chg = round(((spot_ltp - prev_day_close) / prev_day_close) * 100, 2)
    current_vix = round(float(df_vix["Close"].iloc[-1]), 2) if not df_vix.empty else 15.50

    df["EMA9"] = df["Close"].ewm(span=9, adjust=False).mean()
    df["EMA20"] = df["Close"].ewm(span=20, adjust=False).mean()
    df["EMA50"] = df["Close"].ewm(span=50, adjust=False).mean()
    df["ADX"] = _compute_adx(df, 14)

    tr = pd.concat([
        df["High"] - df["Low"],
        (df["High"] - df["Close"].shift(1)).abs(),
        (df["Low"] - df["Close"].shift(1)).abs(),
    ], axis=1).max(axis=1)
    df["ATR14"] = tr.rolling(14, min_periods=1).mean()
    atr_now = float(df["ATR14"].iloc[-1])
    last_range = float(df["High"].iloc[-1] - df["Low"].iloc[-1])
    prev_range = float(df["High"].iloc[-2] - df["Low"].iloc[-2])
    last_body = float(df["Close"].iloc[-1] - df["Open"].iloc[-1])
    shock_ratio = round(max(last_range, prev_range) / max(atr_now, 1.0), 2)
    is_volatility_shock = shock_ratio >= SHOCK_ATR_MULT
    if last_body < 0 and last_range >= SHOCK_ATR_MULT * atr_now:
        shock_direction = "SUDDEN_FALL"
    elif last_body > 0 and last_range >= SHOCK_ATR_MULT * atr_now:
        shock_direction = "SUDDEN_SPIKE"
    elif is_volatility_shock:
        shock_direction = "VOLATILITY_SHOCK"
    else:
        shock_direction = "NORMAL"

    typical_price = (df["High"] + df["Low"] + df["Close"]) / 3.0
    if df["Volume"].sum() > 0:
        df["VWAP"] = ((typical_price * df["Volume"]).groupby(df.index.date).cumsum() / df["Volume"].groupby(df.index.date).cumsum().replace(0, np.nan)).fillna(df["EMA20"])
    else:
        df["VWAP"] = typical_price.groupby(df.index.date).expanding().mean().reset_index(level=0, drop=True)

    ema9_now, ema20_now, ema50_now, vwap_val = float(df["EMA9"].iloc[-1]), float(df["EMA20"].iloc[-1]), float(df["EMA50"].iloc[-1]), float(df["VWAP"].iloc[-1])
    stretch_atr = round(abs(spot_ltp - ema9_now) / max(atr_now, 1.0), 2)
    is_overextended = stretch_atr >= STRETCH_ATR_MULT
    above_vwap, below_vwap = spot_ltp > vwap_val, spot_ltp < vwap_val

    delta = df["Close"].diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    df["RSI"] = 100 - (100 / (1 + (gain / loss.replace(0, np.nan))))
    latest_rsi, prev_rsi = float(df["RSI"].iloc[-1]), float(df["RSI"].iloc[-3])
    rsi_slope = round(latest_rsi - prev_rsi, 2)

    ema12, ema26 = df["Close"].ewm(span=12, adjust=False).mean(), df["Close"].ewm(span=26, adjust=False).mean()
    df["MACD"] = ema12 - ema26
    df["MACD_Signal"] = df["MACD"].ewm(span=9, adjust=False).mean()
    df["MACD_Hist"] = df["MACD"] - df["MACD_Signal"]
    hist_now, hist_prev = float(df["MACD_Hist"].iloc[-1]), float(df["MACD_Hist"].iloc[-2])
    adx_now = float(df["ADX"].iloc[-1])

    smc = _analyze_institutional_structure(df, spot_ltp)

    htf_bias = "NEUTRAL"
    if df_1h is not None and len(df_1h) >= 30:
        h_ema20 = float(df_1h["Close"].ewm(span=20, adjust=False).mean().iloc[-1])
        h_ema50 = float(df_1h["Close"].ewm(span=50, adjust=False).mean().iloc[-1])
        if spot_ltp > h_ema20 and h_ema20 >= h_ema50:
            htf_bias = "BULLISH"
        elif spot_ltp < h_ema20 and h_ema20 <= h_ema50:
            htf_bias = "BEARISH"
        elif spot_ltp < h_ema50:
            htf_bias = "BEARISH"
        elif spot_ltp > h_ema50:
            htf_bias = "BULLISH"

    today_date = df.index[-1].date()
    today_df, prev_df = df[df.index.date == today_date], df[df.index.date < today_date]
    pdh = float(prev_df.tail(26)["High"].max()) if not prev_df.empty else float(df["High"].max())
    pdl = float(prev_df.tail(26)["Low"].min()) if not prev_df.empty else float(df["Low"].min())
    tdh = float(today_df["High"].max()) if not today_df.empty else pdh
    tdl = float(today_df["Low"].min()) if not today_df.empty else pdl

    ceilings = [lvl for lvl in (pdh, tdh) if lvl > spot_ltp + 8.0]
    floors = [lvl for lvl in (pdl, tdl) if lvl < spot_ltp - 8.0]
    resistance_level = round(min(ceilings) if ceilings else max(pdh, tdh, spot_ltp + 75.0), 2)
    support_level = round(max(floors) if floors else min(pdl, tdl, spot_ltp - 75.0), 2)

    macro = fetch_global_macro_bias()
    score = macro["macro_score"]
    reasons = [f"1H:{htf_bias}", f"SMC:{smc['BOS']}", f"ADX:{adx_now:.0f}"]

    vwap_rejection_drop = (
        below_vwap
        and spot_ltp < ema9_now
        and spot_ltp < ema20_now
        and (tdh - spot_ltp) >= 45.0
        and rsi_slope <= -3.0
    )
    vwap_reclaim_surge = (
        above_vwap
        and spot_ltp > ema9_now
        and spot_ltp > ema20_now
        and (spot_ltp - tdl) >= 45.0
        and rsi_slope >= 3.0
    )

    bearish_breakdown = (
        (spot_ltp < ema9_now and spot_ltp < ema20_now and spot_ltp < ema50_now)
        or smc["BOS"] == "BEARISH_BOS"
        or vwap_rejection_drop
    )
    bullish_breakout = (
        (spot_ltp > ema9_now and spot_ltp > ema20_now and spot_ltp > ema50_now)
        or smc["BOS"] == "BULLISH_BOS"
        or vwap_reclaim_surge
    )

    if bearish_breakdown:
        score -= 32
        reasons.append("Bearish Breakdown / VWAP Rejection")
    elif bullish_breakout:
        score += 32
        reasons.append("Bullish Breakout / VWAP Reclaim")
    elif spot_ltp < ema20_now and spot_ltp < ema9_now:
        score -= 18
    elif spot_ltp > ema20_now and spot_ltp > ema9_now:
        score += 18

    if smc["FVG"] == "BEARISH_FVG":
        score -= 10
    elif smc["FVG"] == "BULLISH_FVG":
        score += 10

    if above_vwap:
        score += 18
        reasons.append("above VWAP")
    elif below_vwap:
        score -= 18
        reasons.append("below VWAP")

    if latest_rsi > 55 and rsi_slope > 0:
        score += 18
    elif latest_rsi < 48 and rsi_slope < 0:
        score -= 18
    elif rsi_slope <= -4.0 and below_vwap:
        score -= 18
    elif rsi_slope >= 4.0 and above_vwap:
        score += 18
    elif rsi_slope > 2.5:
        score += 8
    elif rsi_slope < -2.5:
        score -= 8

    if hist_now > 0 and hist_now > hist_prev:
        score += 12
    elif hist_now < 0 and hist_now < hist_prev:
        score -= 12

    atm_strike = int(round(spot_ltp / 50) * 50)
    pasted_oc = parse_pasted_kite_option_chain(pasted_chain_raw, spot_ltp, dte_days=dte, iv_pct=current_vix)
    nse_oc = None if pasted_oc else fetch_live_nse_option_chain(spot_ltp, expiry_iso, dte_days=dte, iv_pct=current_vix)
    active_oc = pasted_oc or nse_oc

    if active_oc:
        pcr, max_pain, rec_strike = active_oc["PCR"], active_oc["MaxPain"], active_oc["ATMStrike"]
        live_ce_prem, live_pe_prem = active_oc["CE_LTP"], active_oc["PE_LTP"]
        oc_source = "Free Pasted Kite Web Chain" if pasted_oc else f"Free Live NSE ({active_oc['ExpiryUsed']})"
        is_live_oc, chain_df = True, active_oc["ChainDF"]
        ce_delta, ce_theta, pe_delta, pe_theta = active_oc["CE_Delta"], active_oc["CE_Theta"], active_oc["PE_Delta"], active_oc["PE_Theta"]
        ce_gamma, ce_vega = active_oc.get("CE_Gamma", 0.0), active_oc.get("CE_Vega", 0.0)
        pe_gamma, pe_vega = active_oc.get("PE_Gamma", 0.0), active_oc.get("PE_Vega", 0.0)
        if pcr >= 1.15:
            score += 8
        elif pcr <= 0.70:
            score -= 8
    else:
        pcr, max_pain, rec_strike = 0.85, float(round(spot_ltp / 100) * 100), atm_strike
        chain_df = build_kite_style_reference_chain(spot_ltp, dte, iv_pct=current_vix)
        ce_g = compute_bs_greeks(spot_ltp, float(rec_strike), dte, "CE", iv_pct=current_vix)
        pe_g = compute_bs_greeks(spot_ltp, float(rec_strike), dte, "PE", iv_pct=current_vix)
        live_ce_prem, live_pe_prem = ce_g["price"], pe_g["price"]
        ce_delta, ce_theta, pe_delta, pe_theta = ce_g["delta"], ce_g["theta_day"], pe_g["delta"], pe_g["theta_day"]
        ce_gamma, ce_vega, pe_gamma, pe_vega = ce_g["gamma"], ce_g["vega"], pe_g["gamma"], pe_g["vega"]
        oc_source = "Standard BS Reference (Paste Kite Chain above for live OI)"
        is_live_oc = False

    call_wall_strike = int(chain_df.loc[chain_df["OI (in lakhs)"].idxmax(), "Strike"]) if not chain_df.empty else rec_strike + 100
    put_wall_strike = int(chain_df.loc[chain_df["Put OI (in lakhs)"].idxmax(), "Strike"]) if not chain_df.empty else rec_strike - 100

    oc_ce_blocked, oc_pe_blocked = "", ""
    if is_live_oc and not chain_df.empty:
        atm_rows = chain_df[chain_df["Strike"] == rec_strike]
        if not atm_rows.empty:
            r0 = atm_rows.iloc[0]
            ce_ltp_chg, pe_ltp_chg = float(r0.get("Call Chg %", 0.0)), float(r0.get("Put Chg %", 0.0))
            ce_oi_chg, pe_oi_chg = float(r0.get("Call OI Chg %", 0.0)), float(r0.get("Put OI Chg %", 0.0))
            if ce_ltp_chg < -10.0 and pe_ltp_chg < -10.0 and abs(spot_ltp - max_pain) <= 35.0:
                oc_ce_blocked = oc_pe_blocked = f"Max Pain Pin @ ₹{max_pain:,.0f} (straddle decay)"
            elif ce_ltp_chg < -5.0 and ce_oi_chg > 20.0:
                score -= 15
                oc_ce_blocked = f"Heavy Call Writing at {rec_strike} CE"
            if not oc_pe_blocked and pe_ltp_chg < -5.0 and pe_oi_chg > 20.0:
                score += 15
                oc_pe_blocked = f"Heavy Put Writing at {rec_strike} PE"

    score = max(-100, min(100, int(score)))
    return {
        "Spot": round(spot_ltp, 2), "Change": spot_chg, "VIX": current_vix, "VWAP": round(vwap_val, 2),
        "EMA9": round(ema9_now, 2), "EMA20": round(ema20_now, 2),
        "ATR14": round(atr_now, 2), "ShockRatio": shock_ratio, "IsVolatilityShock": is_volatility_shock,
        "ShockDirection": shock_direction, "StretchATR": stretch_atr, "IsOverextended": is_overextended,
        "AboveVWAP": above_vwap, "BelowVWAP": below_vwap, "BearishBreakdown": bearish_breakdown,
        "BullishBreakout": bullish_breakout, "SMC": smc, "ADX": round(adx_now, 1), "HTFBias": htf_bias,
        "MacroSummary": macro["summary"], "OCCEBlocked": oc_ce_blocked, "OCPEBlocked": oc_pe_blocked,
        "PCR": pcr, "MaxPain": max_pain, "CallWall": call_wall_strike, "PutWall": put_wall_strike,
        "OCSource": oc_source, "IsLiveOC": is_live_oc,
        "RSI": round(latest_rsi, 1), "RSISlope": rsi_slope, "Score": score, "ReasonSummary": ", ".join(reasons[:4]),
        "ATMStrike": rec_strike, "LiveCEPrem": live_ce_prem, "LivePEPrem": live_pe_prem,
        "CEDelta": ce_delta, "CEGamma": ce_gamma, "CEVega": ce_vega, "CETheta": ce_theta,
        "PEDelta": pe_delta, "PEGamma": pe_gamma, "PEVega": pe_vega, "PETheta": pe_theta,
        "Resistance": resistance_level, "Support": support_level,
        "DistUp": round(resistance_level - spot_ltp, 1), "DistDown": round(spot_ltp - support_level, 1),
        "Expiry": expiry_label, "DataFrame": df, "ChainDF": chain_df,
    }


def evaluate_live_signal(intel: dict[str, Any]) -> dict[str, Any]:
    score = intel["Score"]
    above_vwap, below_vwap = intel["AboveVWAP"], intel["BelowVWAP"]
    bearish_breakdown, bullish_breakout = intel["BearishBreakdown"], intel["BullishBreakout"]
    adx_now, htf_bias = intel["ADX"], intel["HTFBias"]
    dist_up_pts, dist_down_pts = intel["DistUp"], intel["DistDown"]
    rec_strike = intel["ATMStrike"]
    oc_ce_blocked, oc_pe_blocked = intel.get("OCCEBlocked", ""), intel.get("OCPEBlocked", "")
    guardrail_block = ""

    ema9_now = float(intel["DataFrame"]["EMA9"].iloc[-1])
    ema20_now = float(intel["DataFrame"]["EMA20"].iloc[-1])
    spot_now = float(intel["Spot"])
    rsi_slope = float(intel["RSISlope"])

    ce_momentum_alive = spot_now > ema9_now and spot_now >= ema20_now and rsi_slope >= -1.0
    pe_momentum_alive = spot_now < ema9_now and spot_now <= ema20_now and rsi_slope <= 1.0

    htf_allows_ce = (htf_bias in ("BULLISH", "NEUTRAL")) or bullish_breakout
    htf_allows_pe = (htf_bias in ("BEARISH", "NEUTRAL")) or bearish_breakdown

    if intel.get("IsVolatilityShock"):
        opt_type = "WAIT"
        guardrail_block = (
            f"Sudden {intel.get('ShockDirection', 'VOLATILITY')} Shield ({intel.get('ShockRatio', 0):.1f}x ATR) — "
            "blocking fresh entry to prevent flash-reversal loss"
        )
    elif intel.get("IsOverextended"):
        opt_type = "WAIT"
        guardrail_block = (
            f"Overextended Stretch ({intel.get('StretchATR', 0):.1f}x ATR from 9 EMA) — "
            "wait for pullback instead of chasing"
        )
    elif adx_now < MIN_TREND_ADX and not (bullish_breakout or bearish_breakdown):
        opt_type = "WAIT"
        guardrail_block = f"Sideways Chop (ADX {adx_now:.1f} below {MIN_TREND_ADX:.0f} — wait for BOS)"
    elif score >= MIN_CONVICTION_SCORE and not oc_ce_blocked and above_vwap and ce_momentum_alive and htf_allows_ce and dist_up_pts >= MIN_ROOM_TO_FENCE_PTS:
        opt_type = "CE"
    elif score <= -MIN_CONVICTION_SCORE and not oc_pe_blocked and below_vwap and pe_momentum_alive and htf_allows_pe and dist_down_pts >= MIN_ROOM_TO_FENCE_PTS:
        opt_type = "PE"
    else:
        opt_type = "WAIT"
        if oc_ce_blocked and score >= 0:
            guardrail_block = oc_ce_blocked
        elif oc_pe_blocked and score < 0:
            guardrail_block = oc_pe_blocked
        elif score <= -MIN_CONVICTION_SCORE and not pe_momentum_alive:
            guardrail_block = f"Pullback/Bounce Active (Spot ₹{spot_now:,.0f} above 9/20 EMA or RSI rising {rsi_slope:+.1f}) — PE paused"
        elif score >= MIN_CONVICTION_SCORE and not ce_momentum_alive:
            guardrail_block = f"Dip/Pullback Active (Spot ₹{spot_now:,.0f} below 9/20 EMA or RSI falling {rsi_slope:+.1f}) — CE paused"
        elif score <= -MIN_CONVICTION_SCORE and not htf_allows_pe:
            guardrail_block = f"1H Trend is {htf_bias} without Bearish BOS — waiting for breakdown"
        elif score >= MIN_CONVICTION_SCORE and not htf_allows_ce:
            guardrail_block = f"1H Trend is {htf_bias} without Bullish BOS — waiting for breakout"
        elif abs(score) < MIN_CONVICTION_SCORE:
            guardrail_block = f"Score {score:+d} needs ±{MIN_CONVICTION_SCORE} confirmed strength ({intel['MacroSummary']})"
        elif score >= MIN_CONVICTION_SCORE and not above_vwap:
            guardrail_block = "Bullish score but spot is below VWAP"
        elif score <= -MIN_CONVICTION_SCORE and not below_vwap:
            guardrail_block = "Bearish score but spot is above VWAP"
        elif dist_up_pts < MIN_ROOM_TO_FENCE_PTS:
            guardrail_block = f"Only {dist_up_pts:.0f} pts below ceiling ₹{intel['Resistance']:,.0f}"
        elif dist_down_pts < MIN_ROOM_TO_FENCE_PTS:
            guardrail_block = f"Only {dist_down_pts:.0f} pts above floor ₹{intel['Support']:,.0f}"

    if opt_type == "CE":
        action_side, verdict = "BUY", "CONFIRMED BUY CALL (CE)"
        entry_prem = round(intel["LiveCEPrem"], 2)
        active_delta, active_gamma, active_vega, active_theta_share = intel["CEDelta"], intel["CEGamma"], intel["CEVega"], intel["CETheta"]
        emergency_spot_exit = round(max(ema9_now, float(intel["VWAP"])), 2)
    elif opt_type == "PE":
        action_side, verdict = "BUY", "CONFIRMED BUY PUT (PE)"
        entry_prem = round(intel["LivePEPrem"], 2)
        active_delta, active_gamma, active_vega, active_theta_share = intel["PEDelta"], intel["PEGamma"], intel["PEVega"], intel["PETheta"]
        emergency_spot_exit = round(min(ema9_now, float(intel["VWAP"])), 2)
    else:
        action_side, verdict = "NO TRADE", "SKIP TRADE (GUARDRAIL)"
        entry_prem = round(min(intel["LiveCEPrem"], intel["LivePEPrem"]), 2)
        if score >= 0:
            active_delta, active_gamma, active_vega, active_theta_share = intel["CEDelta"], intel["CEGamma"], intel["CEVega"], intel["CETheta"]
        else:
            active_delta, active_gamma, active_vega, active_theta_share = intel["PEDelta"], intel["PEGamma"], intel["PEVega"], intel["PETheta"]
        emergency_spot_exit = round(float(intel["VWAP"]), 2)

    resolved = dict(intel)
    resolved.update({
        "GuardrailBlock": guardrail_block, "Verdict": verdict, "ActionSide": action_side,
        "OptType": opt_type, "Strike": rec_strike, "Entry": entry_prem, "SL": round(entry_prem * 0.80, 2),
        "ActiveDelta": active_delta, "ActiveGamma": active_gamma, "ActiveVega": active_vega,
        "ActiveThetaShare": active_theta_share, "ActiveThetaPerLot": round(active_theta_share * LOT_SIZE, 2),
        "EmergencySpotExit": emergency_spot_exit,
    })
    return resolved


def style_action_tables(top_df: pd.DataFrame, price_df: pd.DataFrame, is_buy_signal: bool):
    def color_top_row(row):
        buy_bg = "rgba(0, 230, 118, 0.14)" if is_buy_signal else "rgba(158, 158, 158, 0.12)"
        buy_fg = "#00e676" if is_buy_signal else "#bdbdbd"
        return [
            "background-color: #181818; color: #f5f5f5;",
            f"background-color: {buy_bg}; color: {buy_fg}; font-weight: 700;",
            f"background-color: {buy_bg}; color: {buy_fg}; font-weight: 700;",
            "background-color: #181818; color: #e0e0e0;", "background-color: #181818; color: #e0e0e0;",
            "background-color: #181818; color: #ffd54f;", "background-color: #181818; color: #f5f5f5;",
        ]

    def color_price_row(row):
        buy_style = "background-color: rgba(0, 230, 118, 0.15); color: #00e676; font-weight: 700;" if is_buy_signal else "background-color: rgba(158, 158, 158, 0.12); color: #bdbdbd; font-weight: 600;"
        return [
            "background-color: #181818; color: #ffffff; font-weight: 600;",
            "background-color: #181818; color: #ffffff; font-weight: 700;",
            buy_style,
            "background-color: rgba(0, 229, 255, 0.14); color: #4dd0e1; font-weight: 700;",
            "background-color: rgba(255, 82, 82, 0.16); color: #ff5252; font-weight: 700;",
            "background-color: #181818; color: #ffd54f;",
        ]
    return top_df.style.apply(color_top_row, axis=1), price_df.style.apply(color_price_row, axis=1)


def render_kite_colored_chain(df: pd.DataFrame):
    display_df = pd.DataFrame({
        "OI (in lakhs)": df.apply(lambda r: f"{r['Call OI Chg %']:+.2f}%  {r['OI (in lakhs)']:.2f}", axis=1),
        "CE Δ / Θ": df.apply(lambda r: f"Δ {r['CE Δ']:+.2f} | Θ {r['CE Θ/d']:+.1f}", axis=1),
        "Call LTP": df.apply(lambda r: f"{r['Call Chg %']:+.2f}%  {r['Call LTP']:.2f}", axis=1),
        "Strike": df["Strike"].astype(str),
        "Put LTP": df.apply(lambda r: f"{r['Put LTP']:.2f}  {r['Put Chg %']:+.2f}%", axis=1),
        "PE Δ / Θ": df.apply(lambda r: f"Δ {r['PE Δ']:+.2f} | Θ {r['PE Θ/d']:+.1f}", axis=1),
        "Put OI (in lakhs)": df.apply(lambda r: f"{r['Put OI (in lakhs)']:.2f}  {r['Put OI Chg %']:+.2f}%", axis=1),
    })
    atm_flags, ce_chg_list, pe_chg_list = df["Is_ATM"].tolist(), df["Call Chg %"].tolist(), df["Put Chg %"].tolist()

    def style_row(row):
        idx = row.name
        is_atm = atm_flags[idx] if idx < len(atm_flags) else False
        ce_color = "#ff5252" if (ce_chg_list[idx] if idx < len(ce_chg_list) else 0.0) < 0 else "#00e676"
        pe_color = "#00e676" if (pe_chg_list[idx] if idx < len(pe_chg_list) else 0.0) >= 0 else "#ff5252"
        if not is_atm:
            return [
                "background-color: #261f1d; color: #e6e6e6; border-bottom: 1px solid #262626;",
                "background-color: #261f1d; color: #b0bec5; font-size: 11.5px; border-bottom: 1px solid #262626;",
                f"background-color: #261f1d; color: {ce_color}; font-weight: 600; border-bottom: 1px solid #262626;",
                "background-color: #1c1c1c; color: #ffffff; font-weight: 600; text-align: center; border-bottom: 1px solid #262626;",
                f"background-color: #241e1c; color: {pe_color}; font-weight: 600; border-bottom: 1px solid #262626;",
                "background-color: #241e1c; color: #b0bec5; font-size: 11.5px; border-bottom: 1px solid #262626;",
                "background-color: #241e1c; color: #e6e6e6; border-bottom: 1px solid #262626;",
            ]
        return [
            "background-color: #2b2f36; color: #ffffff; font-weight: 700;",
            "background-color: #2b2f36; color: #80d8ff; font-weight: 700;",
            f"background-color: #2b2f36; color: {ce_color}; font-weight: 700;",
            "background-color: #2962ff; color: #ffffff; font-weight: 700; text-align: center;",
            f"background-color: #2b2f36; color: {pe_color}; font-weight: 700;",
            "background-color: #2b2f36; color: #80d8ff; font-weight: 700;",
            "background-color: #2b2f36; color: #ffffff; font-weight: 700;",
        ]

    st.dataframe(display_df.style.apply(style_row, axis=1), use_container_width=True, hide_index=True, height=540)


raw_intel = fetch_predictive_nifty_engine(
    expiry_choice, selected_expiry_iso, days_to_expiry, period_val, interval_val,
    api_key_in, access_token_in, st.session_state.get("pasted_kite_chain_text", ""),
)

if not raw_intel:
    st.error("⚠️ Could not load Nifty data right now. Click **Refresh Now** to try again.")
else:
    intel = evaluate_live_signal(raw_intel)
    session_ok, session_msg = _evaluate_session_guardrail(
        datetime.now(IST_ZONE), days_to_expiry, adx_now=intel["ADX"], abs_score=abs(intel["Score"]), bos_status=intel["SMC"]["BOS"]
    )
    has_price_authority = bool(intel["IsLiveOC"] or use_exact_ltp or allow_est_sizing)
    timing_allows_buy = (not enforce_session_gate) or session_ok
    is_buy_signal = intel["OptType"] in ("CE", "PE") and has_price_authority and timing_allows_buy

    entry_p = max(round(float(exact_ltp_input), 2), 0.01) if use_exact_ltp else max(float(intel["Entry"]), 0.01)
    sl_p = round(entry_p * 0.80, 2)
    sl_pct = ((sl_p - entry_p) / entry_p) * 100.0

    abs_delta = max(abs(float(intel["ActiveDelta"])), 0.15)
    effective_prem_gain = max(round(expected_pt_gain * abs_delta, 2), 1.0)
    lots_needed_for_goal = max(1, math.ceil(profit_goal_rs / max(effective_prem_gain * LOT_SIZE, 1.0)))
    qty_needed_for_goal = lots_needed_for_goal * LOT_SIZE
    est_cost_for_goal_lots = round(entry_p * qty_needed_for_goal, 2)
    est_max_loss_for_goal_lots = round((entry_p - sl_p) * qty_needed_for_goal, 2)
    est_profit_for_goal_lots = round(effective_prem_gain * qty_needed_for_goal, 2)
    goal_lots_target_prem = round(entry_p + effective_prem_gain, 2)
    goal_lots_target_pct = ((goal_lots_target_prem - entry_p) / entry_p) * 100.0

    pts_needed_for_selected_lots = round(profit_goal_rs / max(selected_qty, 1), 2)
    goal_exit_prem = round(entry_p + pts_needed_for_selected_lots, 2)
    selected_target_pct = ((goal_exit_prem - entry_p) / entry_p) * 100.0
    selected_cost = round(entry_p * selected_qty, 2)
    selected_max_loss = round((entry_p - sl_p) * selected_qty, 2)
    selected_theta_decay_rs = round(intel["ActiveThetaShare"] * selected_qty, 2)

    exit_cutoff_time = "2:15 PM IST (before sharp expiry decay)" if days_to_expiry == 0 else "3:05 PM IST (intraday exit)"
    block_reasons = []
    if intel["GuardrailBlock"]:
        block_reasons.append(intel["GuardrailBlock"])
    if enforce_session_gate and not session_ok:
        block_reasons.append(session_msg)
    if not has_price_authority:
        block_reasons.append("No live NSE/Pasted chain—paste Kite Chain or enable 'Allow Est. Prem. Sizing'")
    effective_verdict = intel["Verdict"] if is_buy_signal else f"SKIP TRADE ({' • '.join(block_reasons) if block_reasons else 'FILTERED'})"

    intel_for_sync = dict(intel)
    intel_for_sync["Verdict"] = effective_verdict

    def _run_index_auto_record() -> None:
        recorded, status_msg = auto_record_index_snapshot(
            intel_data=intel_for_sync, is_actionable_buy=is_buy_signal, entry_p=entry_p, sl_p=sl_p,
            t1_p=goal_exit_prem, t2_p=round(goal_exit_prem * 1.15, 2), qty=selected_qty,
            force_outside_hours=force_outside, log_to_profit_analyser=log_to_pa,
        )
        if recorded:
            st.success(f"📡 Auto-Recorded (5m): {status_msg}")
        else:
            st.caption(f"📡 Auto-Tracker (5m): {status_msg}")

    if hasattr(st, "fragment"):
        @st.fragment(run_every=AUTO_RECORD_SECONDS)
        def _index_tracker_fragment() -> None:
            _run_index_auto_record()
        _index_tracker_fragment()
    else:
        _run_index_auto_record()

    if intel.get("IsVolatilityShock"):
        st.error(
            f"🚨 **FLASH MOVE / SHOCK SHIELD ACTIVE ({intel['ShockDirection']} · {intel['ShockRatio']:.1f}x ATR)** — "
            f"If already in a CE/PE trade, **tighten SL to Breakeven/Profit-Lock immediately** or exit on Spot crossing 9 EMA (`₹{intel['EMA9']:,.0f}`) / VWAP (`₹{intel['VWAP']:,.0f}`)."
        )

    if not is_buy_signal and block_reasons:
        st.warning(f"🛡️ **Loss Guardrail Active:** {' • '.join(block_reasons)}")

    st.markdown("### 🎯 Top Action Table: What to Trade, Delta/Theta, Lots Needed & Exit Rules")
    st.caption(
        f"Score: **{intel['Score']:+d}** ({effective_verdict}) • SMC: **{intel['SMC']['BOS']}** • "
        f"1H Trend: **{intel['HTFBias']}** • ADX: **{intel['ADX']:.1f}** • "
        f"Spot: ₹{intel['Spot']:,.2f} (VWAP ₹{intel['VWAP']:,.0f}) • Source: {intel['OCSource']}"
    )
    strike_display = f"{intel['Strike']} {intel['OptType']}" if is_buy_signal else "SKIP (No Trade)"
    side_badge = f"🟢 BUY ({intel['OptType']})" if is_buy_signal else "⚪ NO TRADE"

    top_action_df = pd.DataFrame([{
        "Expiry": expiry_choice, "Action": side_badge, "Suggested Setup": strike_display,
        "Lots Needed for ₹5k": f"{lots_needed_for_goal} lots ({qty_needed_for_goal} qty @ +{effective_prem_gain:.1f} prem pts)",
        "Est. Cost & Max SL": f"~₹{est_cost_for_goal_lots:,.0f} (SL loss: -₹{est_max_loss_for_goal_lots:,.0f})",
        "Selected Lots Plan": f"{lot_multiplier}: +{pts_needed_for_selected_lots:.2f} pts → ₹{goal_exit_prem:.2f} ({selected_target_pct:+.1f}%)",
        "When to Sell / Exit": f"SELL at target / SL / {exit_cutoff_time}",
    }])

    st.markdown("#### 💵 Exact Buy, Sell Target & Stop-Loss Price Table")
    price_action_df = pd.DataFrame([
        {
            "Plan View": f"Selected Lots ({lot_multiplier})", "Contract": strike_display,
            "BUY Price (Entry)": f"BUY @ ₹{entry_p:.2f} (~₹{selected_cost:,.0f})" if is_buy_signal else f"Ref ₹{entry_p:.2f} (SKIP BUY)",
            "SELL Target (Profit)": f"SELL @ ₹{goal_exit_prem:.2f} ({selected_target_pct:+.1f}%) (+{pts_needed_for_selected_lots:.2f} pts → +₹{profit_goal_rs:,.0f})",
            "SELL Stop-Loss (SL)": f"EXIT @ ₹{sl_p:.2f} ({sl_pct:+.1f}%) (-₹{selected_max_loss:,.0f} max loss)",
            "Exit Rule": f"Θ/day ₹{selected_theta_decay_rs:+.0f} | Exit target / SL / {exit_cutoff_time}",
        },
        {
            "Plan View": f"₹5k Goal Lots ({lots_needed_for_goal} lots / {qty_needed_for_goal} qty)", "Contract": strike_display,
            "BUY Price (Entry)": f"BUY @ ₹{entry_p:.2f} (~₹{est_cost_for_goal_lots:,.0f})" if is_buy_signal else f"Ref ₹{entry_p:.2f} (SKIP BUY)",
            "SELL Target (Profit)": f"SELL @ ₹{goal_lots_target_prem:.2f} ({goal_lots_target_pct:+.1f}%) (+{effective_prem_gain:.1f} pts → +₹{est_profit_for_goal_lots:,.0f})",
            "SELL Stop-Loss (SL)": f"EXIT @ ₹{sl_p:.2f} ({sl_pct:+.1f}%) (-₹{est_max_loss_for_goal_lots:,.0f} max loss)",
            "Exit Rule": f"Δ {intel['ActiveDelta']:+.2f} | Exit target / SL / {exit_cutoff_time}",
        },
    ])

    styled_top, styled_price = style_action_tables(top_action_df, price_action_df, is_buy_signal)
    st.dataframe(styled_top, use_container_width=True, hide_index=True)
    st.dataframe(styled_price, use_container_width=True, hide_index=True)

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Active Delta / Gamma", f"Δ {intel['ActiveDelta']:+.2f} · Γ {intel['ActiveGamma']:.4f}", f"Vega ν ₹{intel['ActiveVega']:.2f} / 1% IV")
    m2.metric("Theta Decay / Lot", f"₹{intel['ActiveThetaPerLot']:+.0f}/d", f"VIX {intel['VIX']:.1f} · {days_to_expiry} DTE")
    m3.metric("Lots Needed for Goal", f"{lots_needed_for_goal} Lots", f"{qty_needed_for_goal} qty @ +{effective_prem_gain:.1f} pts")
    m4.metric("Nifty 50 Now", f"₹{intel['Spot']:,.2f}", f"{intel['Change']:+.2f}% · VWAP ₹{intel['VWAP']:,.0f}")
    m5.metric("OI Walls (Put / Call)", f"₹{intel['PutWall']:,} / ₹{intel['CallWall']:,}", f"PCR {intel['PCR']} · Max Pain ₹{intel['MaxPain']:,.0f}")

    with st.expander("🛡️ Live Zero-Loss Trailing SL & What-If Spot Move Simulator", expanded=False):
        sc1, sc2, sc3 = st.columns(3)
        with sc1:
            pos_side = st.selectbox("Running Position", ["CE (Call)", "PE (Put)"], index=0 if intel["OptType"] != "PE" else 1, key="idx_pos_side")
        with sc2:
            pos_entry = st.number_input("Your Entry Premium (₹)", min_value=1.0, value=float(entry_p), step=1.0, key="idx_pos_entry")
        with sc3:
            def_ltp = float(intel["LiveCEPrem"] if pos_side.startswith("CE") else intel["LivePEPrem"])
            pos_peak = st.number_input("Highest / Current Option LTP (₹)", min_value=1.0, value=max(def_ltp, float(entry_p)), step=1.0, key="idx_pos_peak")

        pos_gain_pct = ((pos_peak - pos_entry) / pos_entry) * 100.0 if pos_entry > 0 else 0.0
        if pos_gain_pct >= 65.0:
            pos_phase = "🏆 T2+ RUNNER — Tight Profit Trail"
            rec_trail_sl = round(max(pos_entry * 1.48, pos_peak * 0.90), 2)
        elif pos_gain_pct >= 30.0:
            pos_phase = "🔒 T1 HIT — Profit Locked (Zero Loss)"
            rec_trail_sl = round(max(pos_entry * 1.18, pos_peak * 0.88), 2)
        elif pos_gain_pct >= 12.0:
            pos_phase = "🛡️ BREAKEVEN PROTECTED (Zero Loss)"
            rec_trail_sl = round(pos_entry * 1.01, 2)
        else:
            pos_phase = "⚠️ INITIAL RISK ZONE"
            rec_trail_sl = round(pos_entry * 0.80, 2)

        sm1, sm2, sm3 = st.columns(3)
        sm1.metric("Shield Status", pos_phase, f"{pos_gain_pct:+.1f}% from entry")
        sm2.metric("Recommended Trailing SL", f"₹{rec_trail_sl:.2f}", f"Locked P&L: ₹{(rec_trail_sl - pos_entry) * selected_qty:+,.0f}")
        sm3.metric("Spot Emergency Exit", f"₹{intel['EmergencySpotExit']:,.0f}", f"ATR14: {intel['ATR14']:.1f} pts")

        sim_opt = "CE" if pos_side.startswith("CE") else "PE"
        sim_rows = []
        for move_pts in (-100, -50, 0, 50, 100):
            proj_spot = float(intel["Spot"]) + move_pts
            proj_g = compute_bs_greeks(proj_spot, float(intel["Strike"]), days_to_expiry, sim_opt, iv_pct=intel["VIX"])
            proj_pnl = round((proj_g["price"] - pos_entry) * selected_qty, 0)
            sim_rows.append({
                "Spot Scenario": f"{move_pts:+d} pts (₹{proj_spot:,.0f})",
                f"Projected {intel['Strike']} {sim_opt}": f"₹{proj_g['price']:.2f}",
                "Projected Delta": f"{proj_g['delta']:+.2f}",
                f"Est. P&L ({selected_qty} qty)": f"₹{proj_pnl:+,.0f}",
            })
        st.dataframe(pd.DataFrame(sim_rows), use_container_width=True, hide_index=True)

    st.markdown("### 📊 Nifty Price, VWAP & Speed Chart")
    df_c = intel["DataFrame"].tail(80)
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.05, row_heights=[0.75, 0.25])
    fig.add_trace(go.Candlestick(x=df_c.index, open=df_c["Open"], high=df_c["High"], low=df_c["Low"], close=df_c["Close"], name="Nifty 50", increasing_line_color="#00E676", decreasing_line_color="#FF5252"), row=1, col=1)
    fig.add_trace(go.Scatter(x=df_c.index, y=df_c["EMA9"], mode="lines", name="9 EMA", line=dict(color="#00E5FF", width=1.5)), row=1, col=1)
    fig.add_trace(go.Scatter(x=df_c.index, y=df_c["EMA20"], mode="lines", name="20 EMA", line=dict(color="#FFD700", width=1.6)), row=1, col=1)
    fig.add_trace(go.Scatter(x=df_c.index, y=df_c["VWAP"], mode="lines", name="VWAP", line=dict(color="#FF9800", width=1.6, dash="longdash")), row=1, col=1)
    fig.add_hline(y=intel["Resistance"], line_dash="dot", line_color="#00E676", annotation_text=f"Ceiling: ₹{intel['Resistance']:,.0f}", row=1, col=1)
    fig.add_hline(y=intel["Support"], line_dash="dot", line_color="#FF5252", annotation_text=f"Floor: ₹{intel['Support']:,.0f}", row=1, col=1)
    fig.add_trace(go.Scatter(x=df_c.index, y=df_c["RSI"], mode="lines", name="RSI (14)", line=dict(color="#BB86FC", width=1.6)), row=2, col=1)
    fig.add_hline(y=60, line_dash="dash", line_color="rgba(0,230,118,0.4)", row=2, col=1)
    fig.add_hline(y=40, line_dash="dash", line_color="rgba(255,82,82,0.4)", row=2, col=1)
    fig.update_layout(template="plotly_dark", height=500, margin=dict(l=10, r=65, t=25, b=25), xaxis_rangeslider_visible=False, legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="left", x=0), yaxis=dict(side="right", title="Nifty (₹)"), yaxis2=dict(side="right", title="RSI", range=[15, 85]))
    st.plotly_chart(fig, use_container_width=True, config={"scrollZoom": True})

    st.markdown("---")
    st.markdown(f"### 📋 Option Chain (With Delta & Theta) — {expiry_choice}")
    render_kite_colored_chain(intel["ChainDF"])

    with st.expander("📋 Auto-Recorded Index Log & Profit Analyser Payload"):
        t_df = _load_tracker_df()
        st.dataframe(t_df[t_df["page"] == PAGE_KEY].sort_values("recorded_at_ist", ascending=False).head(20), use_container_width=True, hide_index=True)
        st.code(json.dumps(st.session_state.get("live_scanner_picks", {}).get("Index Options Layman Guide", []), indent=2), language="json")

from utils.auto_end_recorder import end_of_page_auto_record, publish_page_picks

end_of_page_auto_record("Index")
_page_data = locals().get("top_action_df")
publish_page_picks("0002_Index", _page_data)

if live_stream and is_market_open:
    time.sleep(10)
    st.rerun()
elif auto_refresh:
    time.sleep(10)
    st.rerun()
