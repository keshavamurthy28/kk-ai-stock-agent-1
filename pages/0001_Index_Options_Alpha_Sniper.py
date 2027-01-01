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
    page_title="Index Options Alpha Sniper | Expert AI & SMC Guide",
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

PAGE_KEY = "0001_Index_Options_Alpha_Sniper"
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
    "trigger_status",
]

NSE_TRADING_HOLIDAYS_2026: set[date] = {
    date(2026, 1, 15),
    date(2026, 1, 26),
    date(2026, 3, 3),
    date(2026, 3, 26),
    date(2026, 3, 31),
    date(2026, 4, 3),
    date(2026, 4, 14),
    date(2026, 5, 1),
    date(2026, 5, 28),
    date(2026, 6, 26),
    date(2026, 9, 14),
    date(2026, 10, 2),
    date(2026, 10, 20),
    date(2026, 11, 10),
    date(2026, 11, 24),
    date(2026, 12, 25),
}


def _is_nse_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in NSE_TRADING_HOLIDAYS_2026


def _shift_expiry_for_nse_holidays(scheduled_date: date) -> date:
    shifted = scheduled_date
    while not _is_nse_trading_day(shifted):
        shifted -= timedelta(days=1)
    return shifted


def _next_weekday_on_or_after(start_date: date, target_weekday: int) -> date:
    days_ahead = (target_weekday - start_date.weekday()) % 7
    return start_date + timedelta(days=days_ahead)


def _last_weekday_of_month(year: int, month: int, target_weekday: int) -> date:
    next_month_first = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last_day = next_month_first - timedelta(days=1)
    offset = (last_day.weekday() - target_weekday) % 7
    return last_day - timedelta(days=offset)


@st.cache_data(ttl=300)
def get_active_nifty_expiries(today_iso: str) -> list[dict]:
    today_date = date.fromisoformat(today_iso)
    candidate_map: dict[date, bool] = {}
    cursor = _next_weekday_on_or_after(today_date, 1)
    for _ in range(8):
        last_tue = _last_weekday_of_month(cursor.year, cursor.month, 1)
        effective_exp = _shift_expiry_for_nse_holidays(cursor)
        effective_last_tue = _shift_expiry_for_nse_holidays(last_tue)
        candidate_map[effective_exp] = candidate_map.get(effective_exp, False) or (cursor == last_tue)
        candidate_map[effective_last_tue] = True
        cursor += timedelta(days=7)

    for m_offset in range(1, 13):
        yr = today_date.year + (today_date.month - 1 + m_offset) // 12
        mo = (today_date.month - 1 + m_offset) % 12 + 1
        effective_last_tue = _shift_expiry_for_nse_holidays(_last_weekday_of_month(yr, mo, 1))
        if effective_last_tue >= today_date:
            candidate_map[effective_last_tue] = True

    active_dates = sorted(d for d in candidate_map.keys() if d >= today_date)[:8]
    return [
        {"date": d, "iso": d.isoformat(), "label": _format_expiry_label(d, today_date, is_monthly=candidate_map[d])}
        for d in active_dates
    ]


def _estimate_bs_option_price(
    spot: float,
    strike: float,
    dte_days: int,
    opt_type: str,
    iv_pct: float = 15.5,
    rate: float = 0.065,
) -> float:
    if spot <= 0 or strike <= 0:
        return 132.0
    sigma = max(float(iv_pct) / 100.0, 0.08)
    t_years = max(float(dte_days), 0.35) / 365.0
    sqrt_t = math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t_years) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    if opt_type.upper() == "CE":
        price = spot * norm.cdf(d1) - strike * math.exp(-rate * t_years) * norm.cdf(d2)
    else:
        price = strike * math.exp(-rate * t_years) * norm.cdf(-d2) - spot * norm.cdf(-d1)
    return round(max(float(price), 3.5), 2)


def parse_pasted_kite_option_chain(raw_text: str, spot_ltp: float, dte_days: int, iv_pct: float) -> dict | None:
    if not raw_text or len(raw_text.strip()) < 20:
        return None
    clean_text = raw_text.replace(",", "")
    row_pattern = re.compile(
        r"([+-]?\d+(?:\.\d+)?)%\s+"
        r"(\d+(?:\.\d+)?)\s+"
        r"([+-]?\d+(?:\.\d+)?)%\s+"
        r"(\d+(?:\.\d+)?)\s+"
        r"(2\d{4})\s+"
        r"(\d+(?:\.\d+)?)\s+"
        r"([+-]?\d+(?:\.\d+)?)%\s+"
        r"(\d+(?:\.\d+)?)\s+"
        r"([+-]?\d+(?:\.\d+)?)%"
    )
    matches = row_pattern.findall(clean_text)
    if not matches:
        return None

    chain_rows = []
    total_ce_oi = 0.0
    total_pe_oi = 0.0
    for m in matches:
        ce_oi_chg, ce_oi_l, ce_chg, ce_ltp = float(m[0]), float(m[1]), float(m[2]), float(m[3])
        strike = float(m[4])
        pe_ltp, pe_chg, pe_oi_l, pe_oi_chg = float(m[5]), float(m[6]), float(m[7]), float(m[8])
        if not (15000 <= strike <= 35000 and int(strike) % 50 == 0):
            continue
        total_ce_oi += ce_oi_l * 100000.0
        total_pe_oi += pe_oi_l * 100000.0
        chain_rows.append({
            "strike": strike,
            "ce_oi": ce_oi_l * 100000.0,
            "pe_oi": pe_oi_l * 100000.0,
            "ce_ltp": ce_ltp,
            "pe_ltp": pe_ltp,
            "ce_pchange": ce_chg,
            "pe_pchange": pe_chg,
            "ce_oi_chg_pct": ce_oi_chg,
            "pe_oi_chg_pct": pe_oi_chg,
        })

    if not chain_rows:
        return None

    dedup = {r["strike"]: r for r in chain_rows}
    sorted_rows = [dedup[k] for k in sorted(dedup.keys())]
    pcr_match = re.search(r"PCR\s*[:\n\s]+(\d+(?:\.\d+)?)", clean_text, re.IGNORECASE)
    pcr = float(pcr_match.group(1)) if pcr_match else (round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else 1.0)

    mp_match = re.search(r"Max\s*Pain\s*[:\n\s]+(2\d{4})", clean_text, re.IGNORECASE)
    if mp_match:
        max_pain_strike = float(mp_match.group(1))
    else:
        min_pain = float("inf")
        max_pain_strike = float(round(spot_ltp / 50) * 50)
        for pin_row in sorted_rows:
            pin = pin_row["strike"]
            pain = sum(
                (pin - r["strike"]) * r["pe_oi"] if pin > r["strike"]
                else (r["strike"] - pin) * r["ce_oi"] if pin < r["strike"]
                else 0.0
                for r in sorted_rows
            )
            if pain < min_pain:
                min_pain = pain
                max_pain_strike = pin

    atm_row = min(sorted_rows, key=lambda r: abs(r["strike"] - spot_ltp))
    atm_int = int(round(atm_row["strike"]))
    return {
        "ExpiryUsed": "Pasted Kite Web Chain",
        "PCR": pcr,
        "MaxPain": float(max_pain_strike),
        "ATMStrike": atm_int,
        "CE_LTP": atm_row["ce_ltp"] if atm_row["ce_ltp"] > 0 else _estimate_bs_option_price(spot_ltp, float(atm_int), dte_days, "CE", iv_pct),
        "PE_LTP": atm_row["pe_ltp"] if atm_row["pe_ltp"] > 0 else _estimate_bs_option_price(spot_ltp, float(atm_int), dte_days, "PE", iv_pct),
        "ATM_Row": atm_row,
        "Source": "Free Pasted Kite Web Chain",
        "IsLive": True,
    }


def _get_kite_credentials() -> tuple[str, str]:
    sec = {}
    try:
        if "kite" in st.secrets:
            sec = dict(st.secrets["kite"])
    except Exception:
        sec = {}
    api_key = (st.session_state.get("kite_api_key") or sec.get("api_key") or os.getenv("KITE_API_KEY", "")).strip()
    access_token = (st.session_state.get("kite_access_token") or sec.get("access_token") or os.getenv("KITE_ACCESS_TOKEN", "")).strip()
    return api_key, access_token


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
def fetch_live_nse_option_chain(spot_ltp: float, expiry_iso: str):
    oc_data = _fetch_nse_json_direct()
    if not oc_data:
        try:
            from nsepython import nse_optionchain_scalar as _fn
            oc_data, _, _, _ = _fn("NIFTY")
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
            future_or_eq = [item for item in parsed_exps if item[0] >= target_dt]
            target_expiry = future_or_eq[0][1] if future_or_eq else parsed_exps[-1][1]
        else:
            target_expiry = expiries[0]

        chain_rows = []
        total_ce_oi = 0.0
        total_pe_oi = 0.0
        for item in records:
            if item.get("expiryDate") != target_expiry or item.get("strikePrice") is None:
                continue
            ce = item.get("CE") or {}
            pe = item.get("PE") or {}
            ce_oi = float(ce.get("openInterest", 0) or 0)
            pe_oi = float(pe.get("openInterest", 0) or 0)
            total_ce_oi += ce_oi
            total_pe_oi += pe_oi
            chain_rows.append({
                "strike": float(item["strikePrice"]),
                "ce_oi": ce_oi,
                "pe_oi": pe_oi,
                "ce_ltp": float(ce.get("lastPrice", 0) or 0),
                "pe_ltp": float(pe.get("lastPrice", 0) or 0),
                "ce_pchange": float(ce.get("pChange", 0) or 0),
                "pe_pchange": float(pe.get("pChange", 0) or 0),
                "ce_oi_chg_pct": float(ce.get("pchangeinOpenInterest", 0) or 0),
                "pe_oi_chg_pct": float(pe.get("pchangeinOpenInterest", 0) or 0),
            })
        if not chain_rows:
            return None

        pcr = round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else 1.0
        min_pain = float("inf")
        max_pain_strike = float(round(spot_ltp / 50) * 50)
        for pin_row in chain_rows:
            pin = pin_row["strike"]
            pain = sum(
                (pin - r["strike"]) * r["pe_oi"] if pin > r["strike"]
                else (r["strike"] - pin) * r["ce_oi"] if pin < r["strike"]
                else 0.0
                for r in chain_rows
            )
            if pain < min_pain:
                min_pain = pain
                max_pain_strike = pin

        atm_row = min(chain_rows, key=lambda r: abs(r["strike"] - spot_ltp))
        return {
            "ExpiryUsed": target_expiry,
            "PCR": pcr,
            "MaxPain": float(max_pain_strike),
            "ATMStrike": int(round(atm_row["strike"])),
            "CE_LTP": atm_row["ce_ltp"] if atm_row["ce_ltp"] > 0 else 132.0,
            "PE_LTP": atm_row["pe_ltp"] if atm_row["pe_ltp"] > 0 else 135.0,
            "ATM_Row": atm_row,
            "Source": f"Free Live NSE ({target_expiry})",
            "IsLive": True,
        }
    except Exception:
        return None


def _analyze_institutional_structure(df: pd.DataFrame, spot_ltp: float) -> dict[str, Any]:
    """Detects SMC Market Structure (BOS/CHoCH), Fair Value Gaps (FVG), and Intraday Fibonacci Zone."""
    recent = df.tail(30).copy()
    swing_high = float(recent["High"].iloc[:-2].max())
    swing_low = float(recent["Low"].iloc[:-2].min())
    fib_range = max(swing_high - swing_low, 1.0)
    fib_50 = swing_high - 0.50 * fib_range
    fib_618 = swing_high - 0.618 * fib_range

    fvg_bias = "NONE"
    for idx in range(len(recent) - 4, len(recent) - 1):
        if idx >= 1:
            c0_low = float(recent["Low"].iloc[idx - 1])
            c2_high = float(recent["High"].iloc[idx + 1])
            c0_high = float(recent["High"].iloc[idx - 1])
            c2_low = float(recent["Low"].iloc[idx + 1])
            if c2_high < c0_low and spot_ltp <= c0_low:
                fvg_bias = "BEARISH_FVG"
            elif c2_low > c0_high and spot_ltp >= c0_high:
                fvg_bias = "BULLISH_FVG"

    ema50_now = float(df["EMA50"].iloc[-1])
    bos_status = "RANGE"
    if spot_ltp < swing_low or (spot_ltp < fib_618 and spot_ltp < ema50_now):
        bos_status = "BEARISH_BOS"
    elif spot_ltp > swing_high or (spot_ltp > fib_50 and spot_ltp > ema50_now):
        bos_status = "BULLISH_BOS"

    return {
        "SwingHigh": round(swing_high, 2),
        "SwingLow": round(swing_low, 2),
        "Fib618": round(fib_618, 2),
        "FVG": fvg_bias,
        "BOS": bos_status,
    }


def _evaluate_session_guardrail(
    dt_ist: datetime,
    dte: int,
    adx_now: float = 20.0,
    abs_score: int = 0,
    bos_status: str = "RANGE",
) -> tuple[bool, str]:
    t = dt_ist.time()
    if dt_ist.weekday() >= 5 or t < dt_time(9, 15) or t > dt_time(15, 30):
        return False, "Outside NSE market hours (09:15–15:30 IST)."
    if dt_time(9, 15) <= t < dt_time(9, 20):
        return False, "Opening 5-min volatility window (09:15–09:20 IST)."
    if dt_time(11, 45) <= t <= dt_time(13, 15):
        if adx_now >= 20.0 or abs_score >= 42 or bos_status in ("BEARISH_BOS", "BULLISH_BOS"):
            return True, f"Midday Momentum/BOS Active (ADX {adx_now:.1f}, {bos_status})."
        return False, f"Midday low-ADX chop (11:45–13:15 IST, ADX {adx_now:.1f} < 20)."
    if dte == 0 and t >= dt_time(14, 30):
        return False, "Expiry-day late window (after 14:30 IST): extreme theta decay."
    return True, "Favorable intraday trend window."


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


def _sync_to_profit_analyser(intel_data: dict, qty: int, bucket: str, log_to_ledger: bool) -> None:
    is_skip = bool(intel_data["SkipReason"]) or intel_data["OptType"] == "WAIT"
    picks_store = st.session_state.setdefault("live_scanner_picks", {})
    if not is_skip and intel_data["OptType"] in ("CE", "PE"):
        contract_sym = f"NIFTY_{intel_data['Strike']}_{intel_data['OptType']}"
        picks_store["Index Options Alpha Sniper"] = [
            {
                "symbol": contract_sym,
                "side": "BUY",
                "entry": float(intel_data["Entry"]),
                "sl": float(intel_data["SL"]),
                "t1": float(intel_data["T1"]),
                "t2": float(intel_data["T2"]),
                "qty": int(qty),
                "expiry": intel_data["Expiry"],
                "notes": f"{intel_data['SimpleVerdict']} | {intel_data['Expiry']} | Score {intel_data['Score']:+d}",
            }
        ]
        if log_to_ledger:
            trades = st.session_state.setdefault("profit_analyser_trades", [])
            trade_id = f"{PAGE_KEY}_{bucket}_{contract_sym}"
            existing_ids = {t.get("trade_id") for t in trades if isinstance(t, dict)}
            if trade_id not in existing_ids:
                trades.append({
                    "trade_id": trade_id,
                    "recorded_at_ist": datetime.now(IST_ZONE).strftime("%Y-%m-%d %H:%M:%S"),
                    "bucket_ist": bucket,
                    "source_page": PAGE_KEY,
                    "symbol": contract_sym,
                    "side": "BUY",
                    "qty": int(qty),
                    "entry": float(intel_data["Entry"]),
                    "sl": float(intel_data["SL"]),
                    "t1": float(intel_data["T1"]),
                    "t2": float(intel_data["T2"]),
                    "spot": float(intel_data["Spot"]),
                    "pcr": float(intel_data["PCR"]),
                    "max_pain": float(intel_data["MaxPain"]),
                    "status": "AUTO_TRACKED",
                })
    else:
        picks_store["Index Options Alpha Sniper"] = []


def auto_record_sniper_snapshot(
    intel_data: dict,
    qty: int,
    force_outside_hours: bool = False,
    log_to_profit_analyser: bool = True,
) -> tuple[bool, str]:
    now_z = datetime.now(IST_ZONE)
    bucket = _five_min_bucket(now_z)
    market_open_now = now_z.weekday() < 5 and dt_time(9, 15) <= now_z.time() <= dt_time(15, 30)
    if not force_outside_hours and not market_open_now:
        return False, f"Market closed (09:15–15:30 IST). Current IST: {now_z:%H:%M:%S}. No market-hours write."

    symbol_tag = f"NIFTY_{intel_data['Strike']}_{intel_data['OptType']}"
    df = _load_tracker_df()
    duplicate = ((df["bucket_ist"] == bucket) & (df["page"] == PAGE_KEY) & (df["symbol"] == symbol_tag)).any()
    _sync_to_profit_analyser(intel_data, qty=qty, bucket=bucket, log_to_ledger=log_to_profit_analyser)
    if duplicate:
        return False, f"Already recorded `{symbol_tag}` for `{bucket} IST`."

    new_row = pd.DataFrame([{
        "recorded_at_ist": now_z.strftime("%Y-%m-%d %H:%M:%S"),
        "bucket_ist": bucket,
        "page": PAGE_KEY,
        "category": "Index Options",
        "symbol": symbol_tag,
        "ltp": float(intel_data["Spot"]),
        "change_pct": float(intel_data["Change"]),
        "pcr": float(intel_data["PCR"]),
        "max_pain": float(intel_data["MaxPain"]),
        "verdict": intel_data["SimpleVerdict"],
        "strike": int(intel_data["Strike"]),
        "opt_type": intel_data["OptType"],
        "entry": float(intel_data["Entry"]),
        "sl": float(intel_data["SL"]),
        "t1": float(intel_data["T1"]),
        "t2": float(intel_data["T2"]),
        "trigger_status": intel_data["TriggerStatus"],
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
kite_api_key, kite_access_token = _get_kite_credentials()

head_col1, head_col2 = st.columns([3, 1.2])
with head_col1:
    st.title("⚡ Nifty Options Alpha Sniper (Expert AI + SMC + OI Engine)")
    st.markdown(
        "Multi-factor **SMC BOS/FVG + Intraday VWAP/EMA + Global Macro + OI Guardrail** engine for **Nifty CE/PE buying** — "
        "catches **intraday breakdowns & breakouts**, supports **100% free NSE/Kite copy-paste**, and auto-releases on bounces."
    )

with head_col2:
    st.markdown("<br>", unsafe_allow_html=True)
    r_col1, r_col2 = st.columns([1.2, 1])
    with r_col1:
        if st.button("🔄 Refresh Now", type="primary", use_container_width=True):
            st.cache_data.clear()
            st.toast("Updating Nifty, SMC Structure & Option Chain...", icon="⚡")
            st.rerun()
    with r_col2:
        auto_refresh = st.toggle("Auto (10s)", value=False)
    market_badge = "🟢 Market Open" if is_market_open else "🟡 Market Closed"
    st.caption(f"{market_badge} • **{now_ist.strftime('%I:%M:%S %p IST')}**")

st.markdown("---")

col_c1, col_c2, col_c3, col_c4 = st.columns([2, 1.4, 1.4, 1.2])
with col_c1:
    expiry_choice = st.selectbox("📅 Expiry Date", expiry_labels, index=0)
with col_c2:
    lot_multiplier = st.selectbox(
        f"📦 How Many Lots? (1 Lot = {LOT_SIZE} Qty)",
        [f"1 Lot ({LOT_SIZE} Qty)", f"2 Lots ({LOT_SIZE * 2} Qty)", f"4 Lots ({LOT_SIZE * 4} Qty)", f"8 Lots ({LOT_SIZE * 8} Qty)"],
        index=0,
    )
with col_c3:
    timeframe_choice = st.selectbox("⏱️ Chart Speed", ["5m (Quick Scalp)", "15m (Intraday)", "1h (Broader Move)"], index=0)
with col_c4:
    allow_estimated_action = st.toggle("Allow Est. Prem. Sizing", value=True)
    log_to_pa = st.toggle("Push to Profit Analyser", value=True)
    force_outside = st.checkbox("Test outside hours", value=False)

with st.expander("📋 Paste Free Kite Web Option Chain Text (Ctrl+A → Ctrl+C from Kite — 100% Free)", expanded=False):
    pasted_chain_text = st.text_area(
        "Paste Kite Option Chain text here",
        value=st.session_state.get("pasted_kite_chain_text", ""),
        height=105,
        placeholder="Paste copied text from Kite Option Chain here...",
        key="sniper_kite_chain_paste_box",
    )
    p_col1, p_col2 = st.columns([1, 1])
    with p_col1:
        if st.button("✅ Apply Pasted Option Chain", use_container_width=True):
            st.session_state["pasted_kite_chain_text"] = pasted_chain_text
            st.rerun()
    with p_col2:
        if st.button("🗑️ Clear Pasted Chain (Use Free NSE Auto-Sync)", use_container_width=True):
            st.session_state["pasted_kite_chain_text"] = ""
            st.rerun()

qty_map = {
    f"1 Lot ({LOT_SIZE} Qty)": LOT_SIZE,
    f"2 Lots ({LOT_SIZE * 2} Qty)": LOT_SIZE * 2,
    f"4 Lots ({LOT_SIZE * 4} Qty)": LOT_SIZE * 4,
    f"8 Lots ({LOT_SIZE * 8} Qty)": LOT_SIZE * 8,
}
selected_qty = qty_map[lot_multiplier]
selected_expiry_iso = label_to_iso[expiry_choice]
selected_expiry_date = date.fromisoformat(selected_expiry_iso)
dte_days = max(0, (selected_expiry_date - now_ist.date()).days)
period_val, interval_val = {"5m (Quick Scalp)": ("2d", "5m"), "15m (Intraday)": ("5d", "15m"), "1h (Broader Move)": ("1mo", "1h")}[timeframe_choice]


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
def fetch_predictive_nifty_engine(
    expiry_label: str,
    expiry_iso: str,
    dte: int,
    period: str,
    interval: str,
    api_key: str,
    access_token: str,
    pasted_chain_raw: str,
):
    nifty = yf.Ticker("^NSEI")
    vix = yf.Ticker("^INDIAVIX")
    df = nifty.history(period=period, interval=interval, auto_adjust=True)
    df_1h = nifty.history(period="1mo", interval="1h", auto_adjust=True)
    df_1d = nifty.history(period="5d", interval="1d", auto_adjust=True)
    df_vix = vix.history(period="2d", interval="1d", auto_adjust=True)
    if df is None or df.empty or len(df) < 35:
        return None

    kite_spot = fetch_kite_spot_ltp(api_key, access_token)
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
        df["VWAP"] = (
            (typical_price * df["Volume"]).groupby(df.index.date).cumsum()
            / df["Volume"].groupby(df.index.date).cumsum().replace(0, np.nan)
        ).fillna(df["EMA20"])
    else:
        df["VWAP"] = typical_price.groupby(df.index.date).expanding().mean().reset_index(level=0, drop=True)

    ema9_now = float(df["EMA9"].iloc[-1])
    ema20_now = float(df["EMA20"].iloc[-1])
    ema50_now = float(df["EMA50"].iloc[-1])
    vwap_val = float(df["VWAP"].iloc[-1])
    stretch_atr = round(abs(spot_ltp - ema9_now) / max(atr_now, 1.0), 2)
    is_overextended = stretch_atr >= STRETCH_ATR_MULT
    above_vwap = spot_ltp > vwap_val
    below_vwap = spot_ltp < vwap_val

    delta = df["Close"].diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    df["RSI"] = 100 - (100 / (1 + (gain / loss.replace(0, np.nan))))
    latest_rsi = float(df["RSI"].iloc[-1])
    prev_rsi = float(df["RSI"].iloc[-3])
    rsi_slope = round(latest_rsi - prev_rsi, 2)

    ema12 = df["Close"].ewm(span=12, adjust=False).mean()
    ema26 = df["Close"].ewm(span=26, adjust=False).mean()
    df["MACD"] = ema12 - ema26
    df["MACD_Signal"] = df["MACD"].ewm(span=9, adjust=False).mean()
    df["MACD_Hist"] = df["MACD"] - df["MACD_Signal"]
    hist_now = float(df["MACD_Hist"].iloc[-1])
    hist_prev = float(df["MACD_Hist"].iloc[-2])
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
    today_df = df[df.index.date == today_date]
    prev_df = df[df.index.date < today_date]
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
    plain_reasons = [f"1H:{htf_bias}", f"SMC:{smc['BOS']}", f"ADX:{adx_now:.0f}"]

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
        plain_reasons.append("Bearish Breakdown / VWAP Rejection")
    elif bullish_breakout:
        score += 32
        plain_reasons.append("Bullish Breakout / VWAP Reclaim")
    elif spot_ltp < ema20_now and spot_ltp < ema9_now:
        score -= 18
        plain_reasons.append("Below 9 & 20 EMA")
    elif spot_ltp > ema20_now and spot_ltp > ema9_now:
        score += 18
        plain_reasons.append("Above 9 & 20 EMA")

    if smc["FVG"] == "BEARISH_FVG":
        score -= 10
        plain_reasons.append("Bearish FVG Active")
    elif smc["FVG"] == "BULLISH_FVG":
        score += 10
        plain_reasons.append("Bullish FVG Active")

    if above_vwap:
        score += 18
        plain_reasons.append("Spot ABOVE VWAP")
    elif below_vwap:
        score -= 18
        plain_reasons.append("Spot BELOW VWAP")

    if latest_rsi > 55 and rsi_slope > 0:
        score += 18
        plain_reasons.append(f"RSI rising ({latest_rsi:.1f})")
    elif latest_rsi < 48 and rsi_slope < 0:
        score -= 18
        plain_reasons.append(f"RSI falling ({latest_rsi:.1f})")
    elif rsi_slope <= -4.0 and below_vwap:
        score -= 18
        plain_reasons.append(f"Sharp RSI drop ({latest_rsi:.1f}, {rsi_slope:+.1f})")
    elif rsi_slope >= 4.0 and above_vwap:
        score += 18
        plain_reasons.append(f"Sharp RSI surge ({latest_rsi:.1f}, {rsi_slope:+.1f})")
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
    nse_oc = None if pasted_oc else fetch_live_nse_option_chain(spot_ltp, expiry_iso)
    oc_data = pasted_oc or nse_oc

    oc_ce_blocked = ""
    oc_pe_blocked = ""
    if oc_data:
        pcr = oc_data["PCR"]
        max_pain = oc_data["MaxPain"]
        rec_strike = oc_data["ATMStrike"]
        live_ce_prem = oc_data["CE_LTP"]
        live_pe_prem = oc_data["PE_LTP"]
        oc_source = oc_data["Source"]
        is_live_oc = bool(oc_data.get("IsLive", True))
        if pcr >= 1.15:
            score += 8
        elif pcr <= 0.70:
            score -= 8
        atm_row = oc_data.get("ATM_Row") or {}
        ce_ltp_chg = float(atm_row.get("ce_pchange", 0.0))
        pe_ltp_chg = float(atm_row.get("pe_pchange", 0.0))
        ce_oi_chg = float(atm_row.get("ce_oi_chg_pct", 0.0))
        pe_oi_chg = float(atm_row.get("pe_oi_chg_pct", 0.0))
        if ce_ltp_chg < -10.0 and pe_ltp_chg < -10.0 and abs(spot_ltp - max_pain) <= 35.0:
            pin_msg = f"Max Pain Pin @ ₹{max_pain:,.0f} (straddle decay)"
            oc_ce_blocked = oc_pe_blocked = pin_msg
        elif ce_ltp_chg < -5.0 and ce_oi_chg > 20.0:
            score -= 15
            oc_ce_blocked = f"Heavy Call Writing at {rec_strike} CE"
        if not oc_pe_blocked and pe_ltp_chg < -5.0 and pe_oi_chg > 20.0:
            score += 15
            oc_pe_blocked = f"Heavy Put Writing at {rec_strike} PE"
    else:
        pcr = 0.86
        max_pain = float(round(spot_ltp / 100) * 100)
        rec_strike = atm_strike
        live_ce_prem = _estimate_bs_option_price(spot_ltp, float(rec_strike), dte, "CE", iv_pct=current_vix)
        live_pe_prem = _estimate_bs_option_price(spot_ltp, float(rec_strike), dte, "PE", iv_pct=current_vix)
        oc_source = "Estimated BS Fallback (Paste Kite Chain above for live OI)"
        is_live_oc = False

    score = max(-100, min(100, int(score)))
    dist_up_pts = round(resistance_level - spot_ltp, 1)
    dist_down_pts = round(spot_ltp - support_level, 1)
    ce_40pt_trigger = round(resistance_level - ADVANCE_ALERT_POINTS, 2)
    pe_40pt_trigger = round(support_level + ADVANCE_ALERT_POINTS, 2)
    pts_to_ce_40 = round(max(ce_40pt_trigger - spot_ltp, 0.0), 1)
    pts_to_pe_40 = round(max(spot_ltp - pe_40pt_trigger, 0.0), 1)

    if dist_up_pts <= 0:
        trigger_status = f"CE Ceiling Broken (Above ₹{resistance_level:,.0f})"
    elif dist_down_pts <= 0:
        trigger_status = f"PE Floor Broken (Below ₹{support_level:,.0f})"
    elif dist_up_pts <= ADVANCE_ALERT_POINTS:
        trigger_status = f"Near Upside Ceiling ({dist_up_pts:.0f} pts below ₹{resistance_level:,.0f})"
    elif dist_down_pts <= ADVANCE_ALERT_POINTS:
        trigger_status = f"Near Downside Floor ({dist_down_pts:.0f} pts above ₹{support_level:,.0f})"
    else:
        trigger_status = f"Clear Runway — {dist_up_pts:.0f} pts to ceiling | {dist_down_pts:.0f} pts to floor"

    return {
        "Spot": round(spot_ltp, 2),
        "Change": spot_chg,
        "VIX": current_vix,
        "VWAP": round(vwap_val, 2),
        "EMA9": round(ema9_now, 2),
        "EMA20": round(ema20_now, 2),
        "ATR14": round(atr_now, 2),
        "ShockRatio": shock_ratio,
        "IsVolatilityShock": is_volatility_shock,
        "ShockDirection": shock_direction,
        "StretchATR": stretch_atr,
        "IsOverextended": is_overextended,
        "AboveVWAP": above_vwap,
        "BelowVWAP": below_vwap,
        "BearishBreakdown": bearish_breakdown,
        "BullishBreakout": bullish_breakout,
        "SMC": smc,
        "ADX": round(adx_now, 1),
        "HTFBias": htf_bias,
        "MacroSummary": macro["summary"],
        "OCCEBlocked": oc_ce_blocked,
        "OCPEBlocked": oc_pe_blocked,
        "PCR": pcr,
        "MaxPain": max_pain,
        "OCSource": oc_source,
        "IsLiveOC": is_live_oc,
        "RSI": round(latest_rsi, 1),
        "RSISlope": rsi_slope,
        "Score": score,
        "Reasons": plain_reasons,
        "ATMStrike": rec_strike,
        "LiveCEPrem": live_ce_prem,
        "LivePEPrem": live_pe_prem,
        "Resistance": resistance_level,
        "Support": support_level,
        "DistUp": dist_up_pts,
        "DistDown": dist_down_pts,
        "CE40Trigger": ce_40pt_trigger,
        "PE40Trigger": pe_40pt_trigger,
        "PtsToCE40": pts_to_ce_40,
        "PtsToPE40": pts_to_pe_40,
        "TriggerStatus": trigger_status,
        "Expiry": expiry_label,
        "DTE": dte,
        "DataFrame": df,
    }


def evaluate_live_sniper_signal(intel: dict[str, Any], allow_est: bool) -> dict[str, Any]:
    score = intel["Score"]
    above_vwap = intel["AboveVWAP"]
    below_vwap = intel["BelowVWAP"]
    bearish_breakdown = intel["BearishBreakdown"]
    bullish_breakout = intel["BullishBreakout"]
    adx_now = intel["ADX"]
    htf_bias = intel["HTFBias"]
    dist_up_pts = intel["DistUp"]
    dist_down_pts = intel["DistDown"]
    rec_strike = intel["ATMStrike"]
    oc_ce_blocked = intel.get("OCCEBlocked", "")
    oc_pe_blocked = intel.get("OCPEBlocked", "")
    bos_status = intel["SMC"]["BOS"]

    ema9_now = float(intel["DataFrame"]["EMA9"].iloc[-1])
    ema20_now = float(intel["DataFrame"]["EMA20"].iloc[-1])
    spot_now = float(intel["Spot"])
    rsi_slope = float(intel["RSISlope"])

    ce_momentum_alive = spot_now > ema9_now and spot_now >= ema20_now and rsi_slope >= -1.0
    pe_momentum_alive = spot_now < ema9_now and spot_now <= ema20_now and rsi_slope <= 1.0

    session_ok, session_msg = _evaluate_session_guardrail(
        datetime.now(IST_ZONE), intel["DTE"], adx_now=adx_now, abs_score=abs(score), bos_status=bos_status
    )
    skip_reason = ""

    htf_allows_ce = (htf_bias in ("BULLISH", "NEUTRAL")) or bullish_breakout
    htf_allows_pe = (htf_bias in ("BEARISH", "NEUTRAL")) or bearish_breakdown

    if not session_ok:
        opt_type = "WAIT"
        skip_reason = session_msg
    elif intel.get("IsVolatilityShock"):
        opt_type = "WAIT"
        skip_reason = (
            f"Sudden {intel.get('ShockDirection', 'VOLATILITY')} Shield ({intel.get('ShockRatio', 0):.1f}x ATR) — "
            "blocking fresh entry to prevent flash-reversal loss."
        )
    elif intel.get("IsOverextended"):
        opt_type = "WAIT"
        skip_reason = (
            f"Overextended Stretch ({intel.get('StretchATR', 0):.1f}x ATR from 9 EMA) — "
            "wait for pullback instead of chasing."
        )
    elif adx_now < MIN_TREND_ADX and not (bullish_breakout or bearish_breakdown):
        opt_type = "WAIT"
        skip_reason = f"Sideways Chop (ADX {adx_now:.1f} below {MIN_TREND_ADX:.0f} — wait for BOS)."
    elif score >= MIN_CONVICTION_SCORE and not oc_ce_blocked and above_vwap and ce_momentum_alive and htf_allows_ce and dist_up_pts >= MIN_ROOM_TO_FENCE_PTS:
        opt_type = "CE"
    elif score <= -MIN_CONVICTION_SCORE and not oc_pe_blocked and below_vwap and pe_momentum_alive and htf_allows_pe and dist_down_pts >= MIN_ROOM_TO_FENCE_PTS:
        opt_type = "PE"
    else:
        opt_type = "WAIT"
        if oc_ce_blocked and score >= 0:
            skip_reason = oc_ce_blocked
        elif oc_pe_blocked and score < 0:
            skip_reason = oc_pe_blocked
        elif score <= -MIN_CONVICTION_SCORE and not pe_momentum_alive:
            skip_reason = f"Pullback/Bounce Active (Spot ₹{spot_now:,.0f} above 9/20 EMA or RSI rising {rsi_slope:+.1f}) — PE paused."
        elif score >= MIN_CONVICTION_SCORE and not ce_momentum_alive:
            skip_reason = f"Dip/Pullback Active (Spot ₹{spot_now:,.0f} below 9/20 EMA or RSI falling {rsi_slope:+.1f}) — CE paused."
        elif score <= -MIN_CONVICTION_SCORE and not htf_allows_pe:
            skip_reason = f"1H Trend is {htf_bias} without Bearish BOS — waiting for breakdown."
        elif score >= MIN_CONVICTION_SCORE and not htf_allows_ce:
            skip_reason = f"1H Trend is {htf_bias} without Bullish BOS — waiting for breakout."
        elif abs(score) < MIN_CONVICTION_SCORE:
            skip_reason = f"Conviction score {score:+d} is below ±{MIN_CONVICTION_SCORE} threshold ({intel['MacroSummary']})."
        elif score >= MIN_CONVICTION_SCORE and not above_vwap:
            skip_reason = "Bullish score conflicts with spot below VWAP."
        elif score <= -MIN_CONVICTION_SCORE and not below_vwap:
            skip_reason = "Bearish score conflicts with spot above VWAP."
        elif dist_up_pts < MIN_ROOM_TO_FENCE_PTS:
            skip_reason = f"Only {dist_up_pts:.0f} pts below ceiling ₹{intel['Resistance']:,.0f}."
        elif dist_down_pts < MIN_ROOM_TO_FENCE_PTS:
            skip_reason = f"Only {dist_down_pts:.0f} pts above floor ₹{intel['Support']:,.0f}."

    if opt_type in ("CE", "PE") and not intel["IsLiveOC"] and not allow_est:
        opt_type = "WAIT"
        skip_reason = "Live NSE/Pasted chain offline—paste Kite Chain above or enable 'Allow Est. Prem. Sizing'."

    if opt_type == "CE":
        simple_verdict = "BUY CALL (CE)"
        entry_prem = round(intel["LiveCEPrem"], 2)
    elif opt_type == "PE":
        simple_verdict = "BUY PUT (PE)"
        entry_prem = round(intel["LivePEPrem"], 2)
    else:
        simple_verdict = "SKIP TRADE (GUARDRAIL)"
        entry_prem = round(min(intel["LiveCEPrem"], intel["LivePEPrem"]), 2)

    if opt_type == "CE":
        emergency_spot_exit = round(max(ema9_now, float(intel["VWAP"])), 2)
    elif opt_type == "PE":
        emergency_spot_exit = round(min(ema9_now, float(intel["VWAP"])), 2)
    else:
        emergency_spot_exit = round(float(intel["VWAP"]), 2)

    resolved = dict(intel)
    resolved.update({
        "SimpleVerdict": simple_verdict,
        "OptType": opt_type,
        "Strike": rec_strike,
        "SessionNote": session_msg,
        "SkipReason": skip_reason,
        "Entry": entry_prem,
        "SL": round(entry_prem * 0.80, 2),
        "BreakevenTrigger": round(entry_prem * 1.12, 2),
        "BreakevenSL": round(entry_prem * 1.01, 2),
        "T1": round(entry_prem * 1.30, 2),
        "T1LockSL": round(entry_prem * 1.18, 2),
        "T2": round(entry_prem * 1.65, 2),
        "T2TrailSL": round(entry_prem * 1.48, 2),
        "EmergencySpotExit": emergency_spot_exit,
    })
    return resolved


raw_intel = fetch_predictive_nifty_engine(
    expiry_choice, selected_expiry_iso, dte_days, period_val, interval_val,
    kite_api_key, kite_access_token, st.session_state.get("pasted_kite_chain_text", ""),
)

if not raw_intel:
    st.error("⚠️ Could not load Nifty data right now. Click **Refresh Now** to try again.")
else:
    intel = evaluate_live_sniper_signal(raw_intel, allow_estimated_action)
    is_skip_now = bool(intel["SkipReason"]) or intel["OptType"] == "WAIT"

    def _run_sniper_auto_record() -> None:
        recorded, status_msg = auto_record_sniper_snapshot(
            intel_data=intel, qty=selected_qty, force_outside_hours=force_outside, log_to_profit_analyser=log_to_pa
        )
        if recorded:
            st.success(f"📡 Auto-Recorded (5m): {status_msg}")
        else:
            st.caption(f"📡 Auto-Tracker (5m): {status_msg}")

    if hasattr(st, "fragment"):
        @st.fragment(run_every=AUTO_RECORD_SECONDS)
        def _sniper_tracker_fragment() -> None:
            _run_sniper_auto_record()
        _sniper_tracker_fragment()
    else:
        _run_sniper_auto_record()

    if intel.get("IsVolatilityShock"):
        st.error(
            f"🚨 **FLASH MOVE / SHOCK SHIELD ACTIVE ({intel['ShockDirection']} · {intel['ShockRatio']:.1f}x ATR)** — "
            f"If already in a CE/PE trade, **tighten SL to Breakeven/Profit-Lock immediately** or exit on Spot crossing 9 EMA (`₹{intel['EMA9']:,.0f}`) / VWAP (`₹{intel['VWAP']:,.0f}`)."
        )

    if is_skip_now:
        st.warning(f"### 🛑 SKIP TRADE — {intel['TriggerStatus']}\n**Guardrail Reason:** {intel['SkipReason'] or 'No high-conviction setup right now.'}")
    elif intel["OptType"] == "CE":
        st.success(f"### 👉 ACTION: {intel['SimpleVerdict']} — Strike: **{intel['Strike']} CE** ({intel['TriggerStatus']})")
    else:
        st.error(f"### 👉 ACTION: {intel['SimpleVerdict']} — Strike: **{intel['Strike']} PE** ({intel['TriggerStatus']})")

    vwap_plain = "Above VWAP" if intel["AboveVWAP"] else "Below VWAP"
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Nifty Now", f"₹{intel['Spot']:,.2f}", f"{intel['Change']:+.2f}% · {vwap_plain}")
    m2.metric("AI Direction Score", f"{intel['Score']:+d} / 100", f"SMC:{intel['SMC']['BOS']} · 1H:{intel['HTFBias']}")
    m3.metric("ADX / RSI", f"ADX {intel['ADX']:.1f} · RSI {intel['RSI']}", f"VWAP ₹{intel['VWAP']:,.0f}")
    m4.metric("40-Pt Triggers (CE / PE)", f"₹{intel['CE40Trigger']:,.0f} / ₹{intel['PE40Trigger']:,.0f}", f"Fences ₹{intel['Resistance']:,.0f} / ₹{intel['Support']:,.0f}")
    m5.metric("PCR / Pin Zone", f"{intel['PCR']} / ₹{intel['MaxPain']:,.0f}", intel["OCSource"])

    st.caption("Signal & SMC Checks: " + " • ".join(intel["Reasons"]) + f" • Session: {intel['SessionNote']}")
    st.markdown("---")

    total_investment = round(intel["Entry"] * selected_qty, 2)
    total_risk_amt = round((intel["Entry"] - intel["SL"]) * selected_qty, 2)
    potential_profit_t1 = round((intel["T1"] - intel["Entry"]) * selected_qty, 2)
    potential_profit_t2 = round((intel["T2"] - intel["Entry"]) * selected_qty, 2)

    st.markdown(f"### ✅ Guardrailed Action Plan ({lot_multiplier} = {selected_qty} Qty)")
    pb1, pb2, pb3 = st.columns(3)
    with pb1:
        st.markdown("#### 1. Entry & Filter Gate")
        if is_skip_now:
            st.write(f"• **Do NOT enter right now.** {intel['SkipReason']}\n• **CE Watch:** **₹{intel['CE40Trigger']:,.0f}**\n• **PE Watch:** **₹{intel['PE40Trigger']:,.0f}**")
        else:
            st.write(f"• Contract: **{intel['Strike']} {intel['OptType']}** (~₹{intel['Entry']:.2f} ref. premium).\n• **Capital ({selected_qty} qty):** ~**₹{total_investment:,.0f}**.\n• **Invalidation:** Exit if Nifty flips across VWAP (₹{intel['VWAP']:,.0f}).")
    with pb2:
        st.markdown("#### 2. Profit Booking Plan")
        st.write(f"• **Target 1 (₹{intel['T1']:.2f}):** ~**+₹{potential_profit_t1:,.0f}**\n• **Target 2 (₹{intel['T2']:.2f}):** ~**+₹{potential_profit_t2:,.0f}**\n• **Time Exit:** Before **14:30 IST** on expiry days or **15:10 IST** regular days.")
    with pb3:
        st.markdown("#### 3. Zero-Loss & Capital Shield")
        st.write(
            f"• **Initial Hard SL (₹{intel['SL']:.2f}):** Max risk ~**₹{total_risk_amt:,.0f}** (-20% cap).\n"
            f"• **No-Loss Trigger (₹{intel['BreakevenTrigger']:.2f}, +12%):** Move SL to **₹{intel['BreakevenSL']:.2f}** (Breakeven +1%).\n"
            f"• **T1 Profit Lock (₹{intel['T1']:.2f}, +30%):** Lock SL at **₹{intel['T1LockSL']:.2f}** (+18% min).\n"
            f"• **T2 Runner Trail (₹{intel['T2']:.2f}, +65%):** Trail SL at **₹{intel['T2TrailSL']:.2f}** (+48% min).\n"
            f"• **Spot Shock Exit:** Exit immediately on 5m close beyond **₹{intel['EmergencySpotExit']:,.0f}** (9 EMA / VWAP) or **>2x ATR** reversal candle."
        )

    with st.expander("🛡️ Live Zero-Loss Trailing SL Calculator (For Your Running Trade)", expanded=False):
        lc1, lc2, lc3 = st.columns(3)
        with lc1:
            user_side = st.selectbox("Running Position", ["CE (Call)", "PE (Put)"], index=0 if intel["OptType"] != "PE" else 1)
        with lc2:
            user_entry = st.number_input("Your Entry Premium (₹)", min_value=1.0, value=float(intel["Entry"]), step=1.0)
        with lc3:
            default_ltp = float(intel["LiveCEPrem"] if user_side.startswith("CE") else intel["LivePEPrem"])
            user_peak_ltp = st.number_input("Highest / Current Option LTP (₹)", min_value=1.0, value=max(default_ltp, float(intel["Entry"])), step=1.0)

        gain_pct = ((user_peak_ltp - user_entry) / user_entry) * 100.0 if user_entry > 0 else 0.0
        if gain_pct >= 65.0:
            shield_phase = "🏆 T2+ RUNNER — Tight Profit Trail"
            rec_sl = round(max(user_entry * 1.48, user_peak_ltp * 0.90), 2)
        elif gain_pct >= 30.0:
            shield_phase = "🔒 T1 HIT — Profit Locked (Zero Loss)"
            rec_sl = round(max(user_entry * 1.18, user_peak_ltp * 0.88), 2)
        elif gain_pct >= 12.0:
            shield_phase = "🛡️ BREAKEVEN PROTECTED (Zero Loss)"
            rec_sl = round(user_entry * 1.01, 2)
        else:
            shield_phase = "⚠️ INITIAL RISK ZONE"
            rec_sl = round(user_entry * 0.80, 2)

        locked_pnl = round((rec_sl - user_entry) * selected_qty, 2)
        s_m1, s_m2, s_m3 = st.columns(3)
        s_m1.metric("Shield Status", shield_phase, f"{gain_pct:+.1f}% from entry")
        s_m2.metric("Recommended Trailing SL", f"₹{rec_sl:.2f}", f"Locked P&L: ₹{locked_pnl:+,.0f}")
        s_m3.metric("Spot Emergency Exit", f"₹{intel['EmergencySpotExit']:,.0f}", f"ATR14: {intel['ATR14']:.1f} pts")

    st.markdown("---")
    st.subheader(f"📊 Price, VWAP & Speed Chart ({timeframe_choice})")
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
    fig.update_layout(template="plotly_dark", height=520, margin=dict(l=10, r=65, t=25, b=25), xaxis_rangeslider_visible=False, legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="left", x=0), yaxis=dict(side="right", title="Nifty (₹)"), yaxis2=dict(side="right", title="RSI", range=[15, 85]))
    st.plotly_chart(fig, use_container_width=True, config={"scrollZoom": True})

    with st.expander("📋 Auto-Recorded Sniper Log & Profit Analyser Payload"):
        t_df = _load_tracker_df()
        st.dataframe(t_df[t_df["page"] == PAGE_KEY].sort_values("recorded_at_ist", ascending=False).head(20), use_container_width=True, hide_index=True)
        st.code(json.dumps(st.session_state.get("live_scanner_picks", {}).get("Index Options Alpha Sniper", []), indent=2), language="json")

from utils.auto_end_recorder import end_of_page_auto_record, publish_page_picks

end_of_page_auto_record("Index_Options_Alpha_Sniper.py")
_page_data = next((_v for _v in (locals().get("picks_df"), locals().get("top_df"), locals().get("df"), locals().get("picks")) if _v is not None and (not hasattr(_v, "empty") or not _v.empty) and (hasattr(_v, "empty") or bool(_v))), None)
publish_page_picks("0001_Index_Options_Alpha_Sniper", _page_data)

if auto_refresh:
    time.sleep(10)
    st.rerun()
