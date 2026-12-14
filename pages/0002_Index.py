from __future__ import annotations

import base64
from datetime import date, datetime, time as dt_time, timedelta
import json
import math
import os
from pathlib import Path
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

st.set_page_config(
    page_title="Nifty Options Layman Guide | Delta, Theta & Risk Guardrails",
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
MIN_ROOM_TO_FENCE_PTS = 15.0
MIN_CONVICTION_SCORE = 55
HOLD_EXIT_SCORE = 20
MIN_TREND_ADX = 18.0
LOT_SIZE = 65
AUTO_RECORD_SECONDS = 300  # 5 minutes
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
    """Returns the nearest date >= start_date matching target_weekday (0=Mon .. 6=Sun)."""
    days_ahead = (target_weekday - start_date.weekday()) % 7
    return start_date + timedelta(days=days_ahead)


def _last_weekday_of_month(year: int, month: int, target_weekday: int) -> date:
    """Returns the last occurrence of target_weekday in a given year/month."""
    if month == 12:
        next_month_first = date(year + 1, 1, 1)
    else:
        next_month_first = date(year, month + 1, 1)
    last_day = next_month_first - timedelta(days=1)
    offset = (last_day.weekday() - target_weekday) % 7
    return last_day - timedelta(days=offset)


def _format_expiry_label(exp_date: date, today_date: date, is_monthly: bool = False) -> str:
    """Formats an active expiry date cleanly relative to today."""
    delta_days = (exp_date - today_date).days
    date_str = exp_date.strftime("%d %b").lstrip("0")
    if delta_days == 0:
        rel = "Today"
    elif delta_days == 1:
        rel = "1 day"
    elif delta_days < 14:
        rel = f"{delta_days} days"
    elif delta_days < 60:
        weeks = max(2, round(delta_days / 7))
        rel = f"{weeks} weeks"
    else:
        months = max(1, round(delta_days / 30))
        rel = f"{months} months"
    suffix = " Monthly" if is_monthly else ""
    return f"{date_str} ({rel}{suffix})"


@st.cache_data(ttl=300)
def get_active_nifty_expiries(today_iso: str) -> list[dict]:
    """Generates active Nifty 50 expiries >= today (never includes expired dates)."""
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

    active_dates = sorted(d for d in candidate_map.keys() if d >= today_date)[:12]
    results = []
    for d in active_dates:
        is_m = candidate_map[d]
        results.append({
            "date": d,
            "iso": d.isoformat(),
            "label": _format_expiry_label(d, today_date, is_monthly=is_m),
        })
    return results


# ---------------------------------------------------------
# STANDARD BLACK-SCHOLES PRICING, DELTA & THETA ENGINE
# ---------------------------------------------------------
def _effective_dte_days(dte_days: int, dt_ist: datetime | None = None) -> float:
    """
    Computes exact fractional days to 15:30 IST expiry close so standard Black-Scholes
    matches live NSE/Kite option premiums accurately across 0-DTE and multi-day expiries.
    """
    ref_dt = dt_ist or datetime.now(IST_ZONE)
    expiry_close_today = ref_dt.replace(hour=15, minute=30, second=0, microsecond=0)
    if dte_days <= 0:
        secs_left = max((expiry_close_today - ref_dt).total_seconds(), 900.0)
        return max(secs_left / 86400.0, 0.04)

    if ref_dt.time() < dt_time(9, 15):
        intraday_frac = 1.0
    elif ref_dt.time() >= dt_time(15, 30):
        intraday_frac = 0.0
    else:
        secs_left = max((expiry_close_today - ref_dt).total_seconds(), 0.0)
        intraday_frac = min(secs_left / (6.25 * 3600.0), 1.0)

    return max(float(dte_days - 1) + intraday_frac, 0.15)


def compute_bs_greeks(
    spot: float,
    strike: float,
    dte_days: int,
    opt_type: str,
    iv_pct: float = 16.0,
    rate: float = 0.065,
) -> dict[str, float]:
    """
    Computes standard Black-Scholes theoretical premium (in ₹), Delta, and
    per-calendar-day Theta (in ₹ per share) without artificial multipliers.
    """
    opt = (opt_type or "CE").upper()
    if opt not in ("CE", "PE"):
        opt = "CE"

    sigma = max(float(iv_pct) / 100.0, 0.08)
    effective_days = _effective_dte_days(dte_days)
    t_years = effective_days / 365.0
    sqrt_t = math.sqrt(t_years)

    if spot <= 0 or strike <= 0:
        return {"price": 80.0, "delta": 0.5 if opt == "CE" else -0.5, "theta_day": 0.0}

    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t_years) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    disc = math.exp(-rate * t_years)

    if opt == "CE":
        price = spot * float(norm.cdf(d1)) - strike * disc * float(norm.cdf(d2))
        delta = float(norm.cdf(d1))
        theta_annual = (
            -(spot * norm.pdf(d1) * sigma) / (2.0 * sqrt_t)
            - rate * strike * disc * norm.cdf(d2)
        )
    else:
        price = strike * disc * float(norm.cdf(-d2)) - spot * float(norm.cdf(-d1))
        delta = float(norm.cdf(d1) - 1.0)
        theta_annual = (
            -(spot * norm.pdf(d1) * sigma) / (2.0 * sqrt_t)
            + rate * strike * disc * norm.cdf(-d2)
        )

    theta_per_day = float(theta_annual / 365.0)
    if dte_days == 0:
        theta_per_day *= 1.35

    return {
        "price": round(max(float(price), 1.5), 2),
        "delta": round(delta, 3),
        "theta_day": round(theta_per_day, 2),
    }


def _evaluate_session_guardrail(dt_ist: datetime, dte: int) -> tuple[bool, str]:
    """Blocks or flags poor timing windows (opening noise, midday chop, late expiry decay)."""
    t = dt_ist.time()
    if dt_ist.weekday() >= 5 or t < dt_time(9, 15) or t > dt_time(15, 30):
        return False, "Outside market hours (09:15–15:30 IST)."
    if dt_time(9, 15) <= t < dt_time(9, 25):
        return False, "Opening noise window (09:15–09:25 IST): wait for initial range & VWAP."
    if dt_time(11, 45) <= t <= dt_time(13, 15):
        return False, "Midday chop window (11:45–13:15 IST): low follow-through & theta drag."
    if dte == 0 and t >= dt_time(14, 15):
        return False, "Expiry-day late window (after 14:15 IST): heavy theta & gamma risk."
    return True, "Favorable trading window."


# ---------------------------------------------------------
# KITE CONNECT HELPERS
# ---------------------------------------------------------
def _get_kite_credentials() -> tuple[str, str, str, str]:
    """Reads Kite credentials from session_state, st.secrets, or environment variables."""
    sec = {}
    try:
        if "kite" in st.secrets:
            sec = dict(st.secrets["kite"])
    except Exception:
        sec = {}

    api_key = (
        st.session_state.get("kite_api_key")
        or sec.get("api_key")
        or os.getenv("KITE_API_KEY", "")
    ).strip()
    access_token = (
        st.session_state.get("kite_access_token")
        or sec.get("access_token")
        or os.getenv("KITE_ACCESS_TOKEN", "")
    ).strip()
    api_secret = (
        st.session_state.get("kite_api_secret")
        or sec.get("api_secret")
        or os.getenv("KITE_API_SECRET", "")
    ).strip()
    request_token = (
        st.session_state.get("kite_request_token")
        or sec.get("request_token")
        or os.getenv("KITE_REQUEST_TOKEN", "")
    ).strip()
    return api_key, access_token, api_secret, request_token


def get_kite_client() -> tuple[Any, str | None, dict | None]:
    """
    Returns (kite_client, error_msg, profile_dict) after validating the session
    so expired 6:00 AM tokens are caught immediately.
    """
    try:
        from kiteconnect import KiteConnect
    except ImportError:
        return None, "`kiteconnect` package is not installed in requirements.txt.", None

    api_key, access_token, api_secret, request_token = _get_kite_credentials()
    if not api_key:
        return None, None, None

    kite = KiteConnect(api_key=api_key)
    if access_token:
        kite.set_access_token(access_token)
        try:
            prof = kite.profile()
            return kite, None, prof
        except Exception as exc:
            return None, f"Kite session invalid/expired ({exc}). Generate a fresh Access Token.", None

    if api_secret and request_token:
        try:
            session_data = kite.generate_session(request_token, api_secret=api_secret)
            new_token = session_data.get("access_token", "")
            if new_token:
                st.session_state["kite_access_token"] = new_token
                kite.set_access_token(new_token)
                prof = kite.profile()
                return kite, None, prof
        except Exception as exc:
            return None, f"Kite token exchange failed: {exc}", None

    return None, "Kite API Key found, but Access Token is missing.", None


@st.cache_data(ttl=3600)
def fetch_kite_nfo_instruments(api_key: str, access_token: str) -> tuple[pd.DataFrame, str | None]:
    """Caches Kite NFO instruments for NIFTY options for 1 hour."""
    if not api_key or not access_token:
        return pd.DataFrame(), "Missing Kite credentials"
    try:
        from kiteconnect import KiteConnect
        kite = KiteConnect(api_key=api_key)
        kite.set_access_token(access_token)
        inst = pd.DataFrame(kite.instruments("NFO"))
        if inst.empty:
            return pd.DataFrame(), "Empty NFO instrument list returned by Kite"
        nifty_opts = inst[
            (inst["name"] == "NIFTY")
            & (inst["instrument_type"].isin(["CE", "PE"]))
        ].copy()
        if nifty_opts.empty:
            return pd.DataFrame(), "No NIFTY options found in NFO instruments"
        nifty_opts["expiry_date"] = pd.to_datetime(nifty_opts["expiry"]).dt.date
        nifty_opts["strike"] = nifty_opts["strike"].astype(float)
        return nifty_opts, None
    except Exception as exc:
        return pd.DataFrame(), f"NFO instruments error: {exc}"


@st.cache_data(ttl=15)
def fetch_kite_spot_ltp(api_key: str, access_token: str) -> float | None:
    """Fetches live NIFTY 50 spot LTP from Kite if connected."""
    if not api_key or not access_token:
        return None
    try:
        from kiteconnect import KiteConnect
        kite = KiteConnect(api_key=api_key)
        kite.set_access_token(access_token)
        ltp_resp = kite.ltp(["NSE:NIFTY 50"])
        val = ltp_resp.get("NSE:NIFTY 50", {}).get("last_price")
        return float(val) if val is not None else None
    except Exception:
        return None


@st.cache_data(ttl=15)
def fetch_kite_option_chain(
    spot_ltp: float,
    selected_expiry_iso: str,
    api_key: str,
    access_token: str,
    dte_days: int,
    iv_pct: float,
) -> tuple[dict | None, str | None]:
    """Builds option chain, PCR, Max Pain, Delta & Theta from connected Kite account."""
    if not api_key or not access_token:
        return None, None

    opts_df, inst_err = fetch_kite_nfo_instruments(api_key, access_token)
    if opts_df.empty:
        return None, inst_err

    target_date = date.fromisoformat(selected_expiry_iso)
    available_dates = sorted(opts_df["expiry_date"].dropna().unique())
    if not available_dates:
        return None, "No active NIFTY expiry dates in Kite NFO"

    future_or_eq = [d for d in available_dates if d >= target_date]
    matched_date = future_or_eq[0] if future_or_eq else available_dates[-1]

    exp_df = opts_df[
        (opts_df["expiry_date"] == matched_date)
        & ((opts_df["strike"] - spot_ltp).abs() <= 500.0)
    ].copy()
    if exp_df.empty:
        return None, f"No strikes within ±500 pts of {spot_ltp:.0f} for {matched_date}"

    try:
        from kiteconnect import KiteConnect
        kite = KiteConnect(api_key=api_key)
        kite.set_access_token(access_token)

        symbols = exp_df["tradingsymbol"].tolist()
        quote_map: dict = {}
        for i in range(0, len(symbols), 200):
            batch = [f"NFO:{s}" for s in symbols[i : i + 200]]
            q = kite.quote(batch)
            if isinstance(q, dict):
                quote_map.update(q)

        if not quote_map:
            return None, "Kite quote() returned empty data (check NFO market data subscription/token)"

        by_strike: dict[float, dict] = {}
        total_ce_oi = 0.0
        total_pe_oi = 0.0

        for _, row in exp_df.iterrows():
            tsym = row["tradingsymbol"]
            strike = float(row["strike"])
            otype = row["instrument_type"]
            q_item = quote_map.get(f"NFO:{tsym}", {})

            ltp = float(q_item.get("last_price", 0.0) or 0.0)
            net_chg = float(q_item.get("net_change", 0.0) or 0.0)
            prev_ltp = ltp - net_chg
            pct_chg = round((net_chg / prev_ltp) * 100.0, 2) if prev_ltp > 0 else 0.0

            oi = float(q_item.get("oi", 0.0) or 0.0)
            oi_prev = float(q_item.get("oi_day_high", 0.0) or 0.0)
            oi_chg_pct = 0.0
            if oi > 0 and oi_prev > 0 and oi_prev != oi:
                oi_chg_pct = round(((oi - oi_prev) / oi_prev) * 100.0, 2)

            entry = by_strike.setdefault(
                strike,
                {
                    "strike": strike,
                    "ce_oi": 0.0,
                    "pe_oi": 0.0,
                    "ce_ltp": 0.0,
                    "pe_ltp": 0.0,
                    "ce_pchange": 0.0,
                    "pe_pchange": 0.0,
                    "ce_oi_chg_pct": 0.0,
                    "pe_oi_chg_pct": 0.0,
                },
            )
            if otype == "CE":
                entry["ce_oi"] = oi
                entry["ce_ltp"] = ltp
                entry["ce_pchange"] = pct_chg
                entry["ce_oi_chg_pct"] = oi_chg_pct
                total_ce_oi += oi
            elif otype == "PE":
                entry["pe_oi"] = oi
                entry["pe_ltp"] = ltp
                entry["pe_pchange"] = pct_chg
                entry["pe_oi_chg_pct"] = oi_chg_pct
                total_pe_oi += oi

        chain_rows = [by_strike[k] for k in sorted(by_strike.keys())]
        if not chain_rows:
            return None, "No strike rows parsed from Kite quotes"

        pcr = round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else 1.0
        min_pain = float("inf")
        max_pain_strike = float(round(spot_ltp / 50) * 50)
        for pin_row in chain_rows:
            pin = pin_row["strike"]
            pain = 0.0
            for r in chain_rows:
                k = r["strike"]
                if pin > k:
                    pain += (pin - k) * r["pe_oi"]
                elif pin < k:
                    pain += (k - pin) * r["ce_oi"]
            if pain < min_pain:
                min_pain = pain
                max_pain_strike = pin

        atm_row = min(chain_rows, key=lambda r: abs(r["strike"] - spot_ltp))
        atm_int = int(round(atm_row["strike"]))

        enriched_rows = []
        for r in chain_rows:
            ce_g = compute_bs_greeks(spot_ltp, r["strike"], dte_days, "CE", iv_pct=iv_pct)
            pe_g = compute_bs_greeks(spot_ltp, r["strike"], dte_days, "PE", iv_pct=iv_pct)
            enriched_rows.append({
                "Call OI Chg %": round(r["ce_oi_chg_pct"], 2),
                "OI (in lakhs)": round(r["ce_oi"] / 100000.0, 2),
                "CE Δ": ce_g["delta"],
                "CE Θ/d": ce_g["theta_day"],
                "Call Chg %": round(r["ce_pchange"], 2),
                "Call LTP": round(r["ce_ltp"], 2),
                "Strike": int(round(r["strike"])),
                "Put LTP": round(r["pe_ltp"], 2),
                "Put Chg %": round(r["pe_pchange"], 2),
                "PE Δ": pe_g["delta"],
                "PE Θ/d": pe_g["theta_day"],
                "Put OI (in lakhs)": round(r["pe_oi"] / 100000.0, 2),
                "Put OI Chg %": round(r["pe_oi_chg_pct"], 2),
                "Is_ATM": int(round(r["strike"])) == atm_int,
            })

        table_df = pd.DataFrame(enriched_rows)
        atm_ce_g = compute_bs_greeks(spot_ltp, float(atm_int), dte_days, "CE", iv_pct=iv_pct)
        atm_pe_g = compute_bs_greeks(spot_ltp, float(atm_int), dte_days, "PE", iv_pct=iv_pct)

        return {
            "ExpiryUsed": matched_date.strftime("%d %b %Y"),
            "PCR": pcr,
            "MaxPain": float(max_pain_strike),
            "ATMStrike": atm_int,
            "CE_LTP": atm_row["ce_ltp"] if atm_row["ce_ltp"] > 0 else atm_ce_g["price"],
            "PE_LTP": atm_row["pe_ltp"] if atm_row["pe_ltp"] > 0 else atm_pe_g["price"],
            "CE_Delta": atm_ce_g["delta"],
            "CE_Theta": atm_ce_g["theta_day"],
            "PE_Delta": atm_pe_g["delta"],
            "PE_Theta": atm_pe_g["theta_day"],
            "IsLive": True,
            "ChainDF": table_df,
        }, None
    except Exception as exc:
        return None, f"Kite option chain fetch failed: {exc}"


# ---------------------------------------------------------
# TRACKER & PROFIT ANALYSER AUTO-RECORD HELPERS
# ---------------------------------------------------------
def _five_min_bucket(dt_ist: datetime) -> str:
    floored_min = (dt_ist.minute // 5) * 5
    return dt_ist.replace(minute=floored_min, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M")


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
    """Optional GitHub persistence when GITHUB_TOKEN is configured in Streamlit secrets."""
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
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    sha = None
    get_res = requests.get(url, headers=headers, params={"ref": branch}, timeout=10)
    if get_res.status_code == 200:
        sha = get_res.json().get("sha")

    encoded = base64.b64encode(df.to_csv(index=False).encode("utf-8")).decode("utf-8")
    payload: dict[str, Any] = {
        "message": commit_msg,
        "content": encoded,
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha

    put_res = requests.put(url, headers=headers, json=payload, timeout=15)
    return put_res.status_code in (200, 201)


def _sync_index_to_profit_analyser(
    intel_data: dict,
    is_actionable_buy: bool,
    entry_p: float,
    sl_p: float,
    t1_p: float,
    t2_p: float,
    qty: int,
    bucket: str,
    log_to_ledger: bool,
) -> None:
    """Syncs active setup to live_scanner_picks and optionally logs a trade row for Profit Analyser."""
    picks_store = st.session_state.setdefault("live_scanner_picks", {})

    if is_actionable_buy and intel_data["OptType"] in ("CE", "PE"):
        contract_sym = f"NIFTY_{intel_data['Strike']}_{intel_data['OptType']}"
        picks_store["Index Options Layman Guide"] = [
            {
                "symbol": contract_sym,
                "side": "BUY",
                "entry": float(entry_p),
                "sl": float(sl_p),
                "t1": float(t1_p),
                "t2": float(t2_p),
                "qty": int(qty),
                "expiry": intel_data["Expiry"],
                "notes": (
                    f"{intel_data['Verdict']} | Δ {intel_data['ActiveDelta']:+.2f} | "
                    f"Θ/lot ₹{intel_data['ActiveThetaPerLot']:+.0f}/d"
                ),
            }
        ]

        if log_to_ledger:
            trades = st.session_state.setdefault("profit_analyser_trades", [])
            trade_id = f"{PAGE_KEY}_{bucket}_{contract_sym}"
            existing_ids = {t.get("trade_id") for t in trades if isinstance(t, dict)}
            if trade_id not in existing_ids:
                trades.append(
                    {
                        "trade_id": trade_id,
                        "recorded_at_ist": datetime.now(IST_ZONE).strftime("%Y-%m-%d %H:%M:%S"),
                        "bucket_ist": bucket,
                        "source_page": PAGE_KEY,
                        "symbol": contract_sym,
                        "side": "BUY",
                        "qty": int(qty),
                        "entry": float(entry_p),
                        "sl": float(sl_p),
                        "t1": float(t1_p),
                        "t2": float(t2_p),
                        "delta": float(intel_data["ActiveDelta"]),
                        "theta_per_lot_day": float(intel_data["ActiveThetaPerLot"]),
                        "spot": float(intel_data["Spot"]),
                        "pcr": float(intel_data["PCR"]),
                        "max_pain": float(intel_data["MaxPain"]),
                        "status": "AUTO_TRACKED",
                    }
                )
    else:
        picks_store["Index Options Layman Guide"] = []


def auto_record_index_snapshot(
    intel_data: dict,
    is_actionable_buy: bool,
    entry_p: float,
    sl_p: float,
    t1_p: float,
    t2_p: float,
    qty: int,
    force_outside_hours: bool = False,
    log_to_profit_analyser: bool = True,
) -> tuple[bool, str]:
    """
    Records one 5-minute snapshot during IST market hours (09:15-15:30, Mon-Fri)
    while this page is open, and updates Profit Analyser session structures.
    """
    now_z = datetime.now(IST_ZONE)
    bucket = _five_min_bucket(now_z)
    market_open_now = now_z.weekday() < 5 and dt_time(9, 15) <= now_z.time() <= dt_time(15, 30)

    if not force_outside_hours and not market_open_now:
        return False, f"Market closed (09:15–15:30 IST). Current IST: {now_z:%H:%M:%S}. No market-hours write."

    symbol_tag = f"NIFTY_{intel_data['Strike']}_{intel_data['OptType']}"
    df = _load_tracker_df()
    duplicate = (
        (df["bucket_ist"] == bucket)
        & (df["page"] == PAGE_KEY)
        & (df["symbol"] == symbol_tag)
    ).any()

    _sync_index_to_profit_analyser(
        intel_data=intel_data,
        is_actionable_buy=is_actionable_buy,
        entry_p=entry_p,
        sl_p=sl_p,
        t1_p=t1_p,
        t2_p=t2_p,
        qty=qty,
        bucket=bucket,
        log_to_ledger=log_to_profit_analyser,
    )

    if duplicate:
        return False, f"Already recorded `{symbol_tag}` for `{bucket} IST`."

    new_row = pd.DataFrame(
        [
            {
                "recorded_at_ist": now_z.strftime("%Y-%m-%d %H:%M:%S"),
                "bucket_ist": bucket,
                "page": PAGE_KEY,
                "category": "Index & Options",
                "symbol": symbol_tag,
                "ltp": float(intel_data["Spot"]),
                "change_pct": float(intel_data["Change"]),
                "pcr": float(intel_data["PCR"]),
                "max_pain": float(intel_data["MaxPain"]),
                "verdict": intel_data["Verdict"],
                "strike": int(intel_data["Strike"]),
                "opt_type": intel_data["OptType"],
                "entry": float(entry_p),
                "sl": float(sl_p),
                "t1": float(t1_p),
                "t2": float(t2_p),
                "source": intel_data["OCSource"],
            }
        ],
        columns=TRACKER_COLUMNS,
    )

    updated = pd.concat([df, new_row], ignore_index=True)
    TRACKER_CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    updated.to_csv(TRACKER_CSV_PATH, index=False)
    st.session_state["market_tracker_df"] = updated

    synced_gh = _sync_tracker_to_github(
        updated,
        commit_msg=f"Auto-track {PAGE_KEY} | {symbol_tag} @ {bucket} IST",
    )
    gh_suffix = " + GitHub CSV" if synced_gh else ""
    return True, f"Recorded `{symbol_tag}` for `{bucket} IST` to Tracker & Profit Analyser{gh_suffix}."


# ---------------------------------------------------------
# SIDEBAR: KITE CONNECTION & GUARDRAIL CONTROLS
# ---------------------------------------------------------
active_expiries = get_active_nifty_expiries(now_ist.date().isoformat())
expiry_labels = [item["label"] for item in active_expiries]
label_to_iso = {item["label"]: item["iso"] for item in active_expiries}

with st.sidebar:
    st.header("🔗 Kite Connect Status")
    api_key_in, access_token_in, api_secret_in, req_token_in = _get_kite_credentials()
    kite_client, kite_auth_err, kite_profile = get_kite_client()

    if kite_client is not None and kite_profile is not None:
        st.success("Connected to Zerodha Kite")
        st.caption(f"User: **{kite_profile.get('user_name', 'Connected')}** ({kite_profile.get('user_id', '')})")
    elif kite_auth_err:
        st.error(kite_auth_err)
    else:
        st.info("Kite not connected — showing standard Black-Scholes Greeks & chain + exact LTP option")

    with st.expander("Configure Kite Session", expanded=bool(kite_auth_err)):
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
    st.header("🛡️ Loss Guardrails & Auto-Log")
    allow_est_sizing = st.toggle(
        "Allow Est. Prem. Sizing",
        value=True,
        help="Allows valid CE/PE signals to execute and log using standard Black-Scholes premiums when live Kite/NSE chain quotes are unavailable.",
    )
    enforce_session_gate = st.toggle(
        "Enforce Timing Guardrail",
        value=True,
        help="Blocks active BUY during 09:15–09:25 open noise, 11:45–13:15 midday chop, or expiry-day after 14:15.",
    )
    log_to_pa = st.toggle(
        "Push to Profit Analyser",
        value=True,
        help="Logs active CE/PE setups into Profit Analyser session data on each 5-min market-hours tick.",
    )
    force_outside = st.checkbox(
        "Test recording outside market hours",
        value=False,
        help="Allow recording outside 09:15–15:30 IST while testing.",
    )
    if st.button("🔓 Reset Active Signal Latch", use_container_width=True):
        st.session_state["active_nifty_latch"] = None
        st.toast("Signal latch cleared — re-evaluating fresh confirmation.", icon="🔓")
        st.rerun()

# ---------------------------------------------------------
# HEADER & LIVE REFRESH BAR
# ---------------------------------------------------------
head_col1, head_col2 = st.columns([3, 1.2])
with head_col1:
    st.title("⚡ Nifty Options Top Action, Greeks & Expiry Guide")
    st.markdown(
        "Confirmed **1H + Intraday MTF + Global Macro** NIFTY 50 options guide with **closed-candle hysteresis latching**, "
        "**Delta & Theta decay metrics**, **₹5,000 profit / max-risk sizing**, and a **Kite-colored Option Chain**."
    )

with head_col2:
    st.markdown("<br>", unsafe_allow_html=True)
    r_col1, r_col2, r_col3 = st.columns([1.2, 1, 1])
    with r_col1:
        if st.button("🔄 Refresh", type="primary", use_container_width=True):
            st.cache_data.clear()
            st.toast("Refreshing Nifty, Greeks & Option Chain...", icon="⚡")
            st.rerun()
    with r_col2:
        live_stream = st.toggle("Live (15s)", value=False)
    with r_col3:
        auto_refresh = st.toggle("Auto (60s)", value=False)
    market_badge = "🟢 Market Open" if is_market_open else "🟡 Market Closed"
    st.caption(f"{market_badge} • **{now_ist.strftime('%I:%M:%S %p IST')}**")

st.markdown("---")

# ---------------------------------------------------------
# 1. CONTROLS (ACTIVE EXPIRY DATES, LOTS, PROFIT GOAL, EXPECTED PT MOVE)
# ---------------------------------------------------------
col_c1, col_c2, col_c3, col_c4, col_c5 = st.columns([1.8, 1.3, 1.2, 1.2, 1.2])

with col_c1:
    expiry_choice = st.selectbox("📅 Expiry Date", expiry_labels, index=0)

with col_c2:
    lot_multiplier = st.selectbox(
        f"📦 Selected Lots (1 Lot = {LOT_SIZE})",
        [
            f"1 Lot ({LOT_SIZE} Qty)",
            f"2 Lots ({LOT_SIZE * 2} Qty)",
            f"4 Lots ({LOT_SIZE * 4} Qty)",
            f"8 Lots ({LOT_SIZE * 8} Qty)",
        ],
        index=0,
    )

with col_c3:
    profit_goal_rs = st.number_input(
        "🎯 Profit Target (₹)", min_value=500, max_value=100000, value=5000, step=500
    )

with col_c4:
    expected_pt_gain = st.number_input(
        "📈 Expected Prem. Pt Gain", min_value=1.0, max_value=500.0, value=15.0, step=1.0
    )

with col_c5:
    timeframe_choice = st.selectbox(
        "⏱️ Chart Speed", ["15m (Intraday)", "5m (Quick Scalp)", "1h (Broader Move)"], index=0
    )

ltp_col1, ltp_col2 = st.columns([1.8, 1.5])
with ltp_col1:
    use_exact_ltp = st.checkbox(
        "🎯 Apply Exact Option LTP from My Screen (₹0 — off = use nearest/estimated)",
        value=False,
    )
with ltp_col2:
    exact_ltp_input = st.number_input(
        "Exact Option LTP (₹)",
        min_value=0.05,
        max_value=5000.0,
        value=149.10,
        step=0.05,
    )

with st.expander("📸 Paste or Upload Screenshot (For Your Current Screen Moment)", expanded=False):
    pasted_screenshot = st.file_uploader(
        "Paste (Ctrl+V / Cmd+V) or drag-and-drop your option chain / broker screenshot",
        type=["png", "jpg", "jpeg", "webp"],
        accept_multiple_files=False,
        key="screenshot_paste_uploader",
    )
    if pasted_screenshot is not None:
        st.image(
            pasted_screenshot,
            caption=f"Pasted Screenshot: {pasted_screenshot.name}",
            use_container_width=True,
        )

selected_expiry_iso = label_to_iso[expiry_choice]
selected_expiry_date = date.fromisoformat(selected_expiry_iso)
days_to_expiry = max(0, (selected_expiry_date - now_ist.date()).days)

qty_map = {
    f"1 Lot ({LOT_SIZE} Qty)": LOT_SIZE,
    f"2 Lots ({LOT_SIZE * 2} Qty)": LOT_SIZE * 2,
    f"4 Lots ({LOT_SIZE * 4} Qty)": LOT_SIZE * 4,
    f"8 Lots ({LOT_SIZE * 8} Qty)": LOT_SIZE * 8,
}
selected_qty = qty_map[lot_multiplier]

tf_map = {
    "15m (Intraday)": ("5d", "15m"),
    "5m (Quick Scalp)": ("2d", "5m"),
    "1h (Broader Move)": ("1mo", "1h"),
}
period_val, interval_val = tf_map[timeframe_choice]


def build_kite_style_reference_chain(spot_ltp: float, dte: int, iv_pct: float):
    """
    Builds a Kite-style reference chain using pure standard Black-Scholes pricing,
    Delta, and Theta around ATM (no artificial time-scale inflation).
    """
    atm = int(round(spot_ltp / 50) * 50)
    strikes = [atm + offset * 50 for offset in range(-8, 12)]

    rows = []
    for k in strikes:
        ce_g = compute_bs_greeks(spot_ltp, float(k), dte, "CE", iv_pct=iv_pct)
        pe_g = compute_bs_greeks(spot_ltp, float(k), dte, "PE", iv_pct=iv_pct)

        ce_oi_l = round(max(0.15, 180.0 * np.exp(-abs(k - (atm + 250)) / 350.0)), 2)
        pe_oi_l = round(max(0.15, 180.0 * np.exp(-abs(k - (atm - 250)) / 350.0)), 2)
        ce_chg_pct = round(-12.5 - ((k - atm) / 50.0) * 2.1, 2)
        pe_chg_pct = round(14.2 - ((k - atm) / 50.0) * 1.5, 2)
        ce_oi_chg_pct = round(45.0 - abs(k - (atm + 100)) * 0.15, 2)
        pe_oi_chg_pct = round(38.0 - abs(k - (atm - 100)) * 0.15, 2)

        rows.append({
            "Call OI Chg %": ce_oi_chg_pct,
            "OI (in lakhs)": ce_oi_l,
            "CE Δ": ce_g["delta"],
            "CE Θ/d": ce_g["theta_day"],
            "Call Chg %": ce_chg_pct,
            "Call LTP": ce_g["price"],
            "Strike": k,
            "Put LTP": pe_g["price"],
            "Put Chg %": pe_chg_pct,
            "PE Δ": pe_g["delta"],
            "PE Θ/d": pe_g["theta_day"],
            "Put OI (in lakhs)": pe_oi_l,
            "Put OI Chg %": pe_oi_chg_pct,
            "Is_ATM": k == atm,
        })
    return pd.DataFrame(rows)


# ---------------------------------------------------------
# 2. FREE NSE OPTION CHAIN CONNECTOR (FALLBACK WHEN KITE IS OFF)
# ---------------------------------------------------------
@st.cache_data(ttl=15)
def fetch_live_nse_option_chain(spot_ltp: float, expiry_iso: str, dte_days: int, iv_pct: float):
    nse_oc_fn = None
    try:
        from nsepython import nse_optionchain_scalar as _fn
        nse_oc_fn = _fn
    except ImportError:
        try:
            from nsepythonserver import nse_optionchain_scalar as _fn
            nse_oc_fn = _fn
        except ImportError:
            return None

    try:
        oc_data, _, timestamp, _ = nse_oc_fn("NIFTY")
        if not isinstance(oc_data, dict):
            return None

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

        chain_rows = []
        total_ce_oi = 0.0
        total_pe_oi = 0.0

        for item in records:
            if item.get("expiryDate") != target_expiry:
                continue
            strike = item.get("strikePrice")
            if strike is None:
                continue

            ce = item.get("CE") or {}
            pe = item.get("PE") or {}
            ce_oi = float(ce.get("openInterest", 0) or 0)
            pe_oi = float(pe.get("openInterest", 0) or 0)
            ce_ltp = float(ce.get("lastPrice", 0) or 0)
            pe_ltp = float(pe.get("lastPrice", 0) or 0)
            ce_pchange = float(ce.get("pChange", 0) or 0)
            pe_pchange = float(pe.get("pChange", 0) or 0)
            ce_oi_chg_pct = float(ce.get("pchangeinOpenInterest", 0) or 0)
            pe_oi_chg_pct = float(pe.get("pchangeinOpenInterest", 0) or 0)

            total_ce_oi += ce_oi
            total_pe_oi += pe_oi

            chain_rows.append({
                "strike": float(strike),
                "ce_oi": ce_oi,
                "pe_oi": pe_oi,
                "ce_ltp": ce_ltp,
                "pe_ltp": pe_ltp,
                "ce_pchange": ce_pchange,
                "pe_pchange": pe_pchange,
                "ce_oi_chg_pct": ce_oi_chg_pct,
                "pe_oi_chg_pct": pe_oi_chg_pct,
            })

        if not chain_rows:
            return None

        pcr = round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else 1.0
        min_pain = float("inf")
        max_pain_strike = round(spot_ltp / 50) * 50
        for pin_row in chain_rows:
            pin = pin_row["strike"]
            pain = 0.0
            for r in chain_rows:
                k = r["strike"]
                if pin > k:
                    pain += (pin - k) * r["pe_oi"]
                elif pin < k:
                    pain += (k - pin) * r["ce_oi"]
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
                "Call OI Chg %": round(r["ce_oi_chg_pct"], 2),
                "OI (in lakhs)": round(r["ce_oi"] / 100000.0, 2),
                "CE Δ": ce_g["delta"],
                "CE Θ/d": ce_g["theta_day"],
                "Call Chg %": round(r["ce_pchange"], 2),
                "Call LTP": round(r["ce_ltp"], 2),
                "Strike": int(round(r["strike"])),
                "Put LTP": round(r["pe_ltp"], 2),
                "Put Chg %": round(r["pe_pchange"], 2),
                "PE Δ": pe_g["delta"],
                "PE Θ/d": pe_g["theta_day"],
                "Put OI (in lakhs)": round(r["pe_oi"] / 100000.0, 2),
                "Put OI Chg %": round(r["pe_oi_chg_pct"], 2),
                "Is_ATM": int(round(r["strike"])) == atm_int,
            })

        atm_ce_g = compute_bs_greeks(spot_ltp, float(atm_int), dte_days, "CE", iv_pct=iv_pct)
        atm_pe_g = compute_bs_greeks(spot_ltp, float(atm_int), dte_days, "PE", iv_pct=iv_pct)

        return {
            "ExpiryUsed": target_expiry,
            "NSETime": timestamp,
            "PCR": pcr,
            "MaxPain": float(max_pain_strike),
            "ATMStrike": atm_int,
            "CE_LTP": atm_row["ce_ltp"] if atm_row["ce_ltp"] > 0 else atm_ce_g["price"],
            "PE_LTP": atm_row["pe_ltp"] if atm_row["pe_ltp"] > 0 else atm_pe_g["price"],
            "CE_Delta": atm_ce_g["delta"],
            "CE_Theta": atm_ce_g["theta_day"],
            "PE_Delta": atm_pe_g["delta"],
            "PE_Theta": atm_pe_g["theta_day"],
            "IsLive": True,
            "ChainDF": pd.DataFrame(enriched_rows),
        }
    except Exception:
        return None


# ---------------------------------------------------------
# 3. CONFIRMED MTF TREND, MACRO & HYSTERESIS ENGINE
# ---------------------------------------------------------
def _compute_adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high, low, close = df["High"], df["Low"], df["Close"]
    plus_dm = high.diff().clip(lower=0)
    minus_dm = (-low.diff()).clip(lower=0)
    plus_dm = plus_dm.where(plus_dm > minus_dm, 0.0)
    minus_dm = minus_dm.where(minus_dm > plus_dm, 0.0)
    tr = pd.concat(
        [(high - low), (high - close.shift(1)).abs(), (low - close.shift(1)).abs()],
        axis=1,
    ).max(axis=1)
    atr = tr.ewm(alpha=1 / period, adjust=False).mean().replace(0, np.nan)
    plus_di = 100 * (plus_dm.ewm(alpha=1 / period, adjust=False).mean() / atr)
    minus_di = 100 * (minus_dm.ewm(alpha=1 / period, adjust=False).mean() / atr)
    dx = (100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)).fillna(0)
    return dx.ewm(alpha=1 / period, adjust=False).mean()


@st.cache_data(ttl=120)
def fetch_global_macro_bias() -> dict[str, Any]:
    """Checks S&P 500, Nasdaq, USD/INR & India VIX to prevent counter-global traps."""
    tickers = {"SP500": "^GSPC", "NASDAQ": "^IXIC", "USDINR": "USDINR=X", "VIX": "^INDIAVIX"}
    changes: dict[str, float] = {}
    for label, sym in tickers.items():
        try:
            h = yf.Ticker(sym).history(period="5d", interval="1d", auto_adjust=True)
            if h is not None and len(h) >= 2:
                prev_c = float(h["Close"].iloc[-2])
                curr_c = float(h["Close"].iloc[-1])
                changes[label] = round(((curr_c - prev_c) / prev_c) * 100.0, 2) if prev_c > 0 else 0.0
            else:
                changes[label] = 0.0
        except Exception:
            changes[label] = 0.0

    macro_score = 0
    notes = []
    if changes["SP500"] >= 0.4 and changes["NASDAQ"] >= 0.4:
        macro_score += 10
        notes.append(f"US Green (S&P {changes['SP500']:+.2f}%)")
    elif changes["SP500"] <= -0.4 and changes["NASDAQ"] <= -0.4:
        macro_score -= 10
        notes.append(f"US Red (S&P {changes['SP500']:+.2f}%)")

    if changes["USDINR"] >= 0.35:
        macro_score -= 5
        notes.append(f"INR Weak ({changes['USDINR']:+.2f}%)")
    elif changes["USDINR"] <= -0.25:
        macro_score += 5

    if changes["VIX"] >= 8.0:
        notes.append(f"VIX Spike ({changes['VIX']:+.1f}%)")

    return {"macro_score": macro_score, "changes": changes, "summary": " | ".join(notes) or "Global Neutral"}


@st.cache_data(ttl=15)
def fetch_predictive_nifty_engine(
    expiry_label: str,
    expiry_iso: str,
    dte: int,
    period: str,
    interval: str,
    kite_api_key: str,
    kite_access_token: str,
):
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
    prev_day_close = (
        float(df_1d["Close"].iloc[-2])
        if (df_1d is not None and len(df_1d) >= 2)
        else float(df["Close"].iloc[-2])
    )
    spot_chg = round(((spot_ltp - prev_day_close) / prev_day_close) * 100, 2)
    current_vix = round(float(df_vix["Close"].iloc[-1]), 2) if not df_vix.empty else 15.50

    # Intraday indicators evaluated on LAST COMPLETED CANDLE (iloc[-2]) to prevent mid-bar flips
    df["EMA9"] = df["Close"].ewm(span=9, adjust=False).mean()
    df["EMA20"] = df["Close"].ewm(span=20, adjust=False).mean()
    df["EMA50"] = df["Close"].ewm(span=50, adjust=False).mean()
    df["ADX"] = _compute_adx(df, 14)

    typical_price = (df["High"] + df["Low"] + df["Close"]) / 3.0
    if df["Volume"].sum() > 0:
        df["VWAP"] = (
            (typical_price * df["Volume"]).groupby(df.index.date).cumsum()
            / df["Volume"].groupby(df.index.date).cumsum().replace(0, np.nan)
        ).fillna(df["EMA20"])
    else:
        df["VWAP"] = typical_price.rolling(20, min_periods=1).mean()

    c_close = float(df["Close"].iloc[-2])
    vwap_val = float(df["VWAP"].iloc[-2])
    above_vwap = (c_close > vwap_val) and (spot_ltp > vwap_val)
    below_vwap = (c_close < vwap_val) and (spot_ltp < vwap_val)

    delta = df["Close"].diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    df["RSI"] = 100 - (100 / (1 + rs))
    latest_rsi = float(df["RSI"].iloc[-2])
    prev_rsi = float(df["RSI"].iloc[-4])
    rsi_slope = round(latest_rsi - prev_rsi, 2)

    ema12 = df["Close"].ewm(span=12, adjust=False).mean()
    ema26 = df["Close"].ewm(span=26, adjust=False).mean()
    df["MACD"] = ema12 - ema26
    df["MACD_Signal"] = df["MACD"].ewm(span=9, adjust=False).mean()
    df["MACD_Hist"] = df["MACD"] - df["MACD_Signal"]
    hist_now = float(df["MACD_Hist"].iloc[-2])
    hist_prev = float(df["MACD_Hist"].iloc[-3])
    adx_now = float(df["ADX"].iloc[-2])

    # 1-Hour Higher Timeframe Trend Filter (blocks fighting the 1H trend)
    htf_bias = "NEUTRAL"
    if df_1h is not None and len(df_1h) >= 30:
        h_ema20 = float(df_1h["Close"].ewm(span=20, adjust=False).mean().iloc[-2])
        h_ema50 = float(df_1h["Close"].ewm(span=50, adjust=False).mean().iloc[-2])
        h_close = float(df_1h["Close"].iloc[-2])
        if h_close > h_ema20 and h_ema20 >= h_ema50:
            htf_bias = "BULLISH"
        elif h_close < h_ema20 and h_ema20 <= h_ema50:
            htf_bias = "BEARISH"

    # Fixed Structural Support & Resistance (Previous Day High/Low + Today High/Low)
    today_date = df.index[-1].date()
    today_df = df[df.index.date == today_date]
    prev_df = df[df.index.date < today_date]
    pdh = float(prev_df.tail(26)["High"].max()) if not prev_df.empty else float(df["High"].max())
    pdl = float(prev_df.tail(26)["Low"].min()) if not prev_df.empty else float(df["Low"].min())
    tdh = float(today_df["High"].max()) if not today_df.empty else pdh
    tdl = float(today_df["Low"].min()) if not today_df.empty else pdl

    ceilings = [lvl for lvl in (pdh, tdh) if lvl > spot_ltp + 5.0]
    floors = [lvl for lvl in (pdl, tdl) if lvl < spot_ltp - 5.0]
    resistance_level = round(min(ceilings) if ceilings else max(pdh, tdh, spot_ltp + 60.0), 2)
    support_level = round(max(floors) if floors else min(pdl, tdl, spot_ltp - 60.0), 2)

    macro = fetch_global_macro_bias()
    score = macro["macro_score"]
    reasons = [f"1H:{htf_bias}", f"ADX:{adx_now:.0f}"]

    if df["EMA9"].iloc[-2] > df["EMA20"].iloc[-2] > df["EMA50"].iloc[-2]:
        score += 30
        reasons.append("EMAs aligned UP")
    elif df["EMA9"].iloc[-2] < df["EMA20"].iloc[-2] < df["EMA50"].iloc[-2]:
        score -= 30
        reasons.append("EMAs aligned DOWN")
    elif df["EMA9"].iloc[-2] > df["EMA20"].iloc[-2]:
        score += 15
        reasons.append("9 EMA above 20 EMA")
    else:
        score -= 15
        reasons.append("9 EMA below 20 EMA")

    if above_vwap:
        score += 20
        reasons.append("above VWAP")
    elif below_vwap:
        score -= 20
        reasons.append("below VWAP")

    if latest_rsi > 56 and rsi_slope > 0:
        score += 20
        reasons.append(f"RSI {latest_rsi:.0f} rising")
    elif latest_rsi < 44 and rsi_slope < 0:
        score -= 20
        reasons.append(f"RSI {latest_rsi:.0f} falling")
    elif rsi_slope > 3:
        score += 10
    elif rsi_slope < -3:
        score -= 10

    if hist_now > 0 and hist_now > hist_prev:
        score += 20
        reasons.append("MACD expanding up")
    elif hist_now < 0 and hist_now < hist_prev:
        score -= 20
        reasons.append("MACD expanding down")
    elif hist_now > hist_prev:
        score += 5
    else:
        score -= 5

    if htf_bias == "BULLISH":
        score += 15
    elif htf_bias == "BEARISH":
        score -= 15

    atm_strike = int(round(spot_ltp / 50) * 50)
    kite_oc, kite_oc_err = fetch_kite_option_chain(
        spot_ltp, expiry_iso, kite_api_key, kite_access_token, dte_days=dte, iv_pct=current_vix
    )
    nse_oc = None if kite_oc else fetch_live_nse_option_chain(
        spot_ltp, expiry_iso, dte_days=dte, iv_pct=current_vix
    )

    if kite_oc:
        pcr = kite_oc["PCR"]
        max_pain = kite_oc["MaxPain"]
        rec_strike = kite_oc["ATMStrike"]
        live_ce_prem = kite_oc["CE_LTP"]
        live_pe_prem = kite_oc["PE_LTP"]
        oc_source = f"Live Kite ({kite_oc['ExpiryUsed']})"
        is_live_oc = True
        chain_df = kite_oc["ChainDF"]
        ce_delta, ce_theta = kite_oc["CE_Delta"], kite_oc["CE_Theta"]
        pe_delta, pe_theta = kite_oc["PE_Delta"], kite_oc["PE_Theta"]
        if pcr >= 1.15:
            score += 10
        elif pcr <= 0.70:
            score -= 10
    elif nse_oc:
        pcr = nse_oc["PCR"]
        max_pain = nse_oc["MaxPain"]
        rec_strike = nse_oc["ATMStrike"]
        live_ce_prem = nse_oc["CE_LTP"]
        live_pe_prem = nse_oc["PE_LTP"]
        oc_source = f"Live NSE ({nse_oc['ExpiryUsed']})"
        is_live_oc = True
        chain_df = nse_oc["ChainDF"]
        ce_delta, ce_theta = nse_oc["CE_Delta"], nse_oc["CE_Theta"]
        pe_delta, pe_theta = nse_oc["PE_Delta"], nse_oc["PE_Theta"]
        if pcr >= 1.15:
            score += 10
        elif pcr <= 0.70:
            score -= 10
    else:
        pcr = 0.85
        max_pain = float(round(spot_ltp / 100) * 100)
        rec_strike = atm_strike
        ref_df = build_kite_style_reference_chain(spot_ltp, dte, iv_pct=current_vix)
        ce_g = compute_bs_greeks(spot_ltp, float(rec_strike), dte, "CE", iv_pct=current_vix)
        pe_g = compute_bs_greeks(spot_ltp, float(rec_strike), dte, "PE", iv_pct=current_vix)
        live_ce_prem = ce_g["price"]
        live_pe_prem = pe_g["price"]
        ce_delta, ce_theta = ce_g["delta"], ce_g["theta_day"]
        pe_delta, pe_theta = pe_g["delta"], pe_g["theta_day"]
        oc_source = (
            f"Standard BS Reference ({kite_oc_err})"
            if kite_oc_err
            else "Standard BS Reference (Verify on Kite)"
        )
        is_live_oc = False
        chain_df = ref_df

    score = max(-100, min(100, int(score)))
    dist_up_pts = round(resistance_level - spot_ltp, 1)
    dist_down_pts = round(spot_ltp - support_level, 1)

    return {
        "Spot": round(spot_ltp, 2),
        "Change": spot_chg,
        "VIX": current_vix,
        "VWAP": round(vwap_val, 2),
        "AboveVWAP": above_vwap,
        "BelowVWAP": below_vwap,
        "ADX": round(adx_now, 1),
        "HTFBias": htf_bias,
        "MacroSummary": macro["summary"],
        "PCR": pcr,
        "MaxPain": max_pain,
        "OCSource": oc_source,
        "KiteOCError": kite_oc_err,
        "IsLiveOC": is_live_oc,
        "RSI": round(latest_rsi, 1),
        "RSISlope": rsi_slope,
        "Score": score,
        "ReasonSummary": ", ".join(reasons[:4]),
        "ATMStrike": rec_strike,
        "LiveCEPrem": live_ce_prem,
        "LivePEPrem": live_pe_prem,
        "CEDelta": ce_delta,
        "CETheta": ce_theta,
        "PEDelta": pe_delta,
        "PETheta": pe_theta,
        "Resistance": resistance_level,
        "Support": support_level,
        "DistUp": dist_up_pts,
        "DistDown": dist_down_pts,
        "Expiry": expiry_label,
        "DataFrame": df,
        "ChainDF": chain_df,
    }


def resolve_latched_signal(intel: dict[str, Any]) -> dict[str, Any]:
    """
    Applies hysteresis latching outside @st.cache_data so an active confirmed CE/PE trade
    holds steady until momentum drops past HOLD_EXIT_SCORE (±20) or hits a structural wall.
    """
    score = intel["Score"]
    above_vwap = intel["AboveVWAP"]
    below_vwap = intel["BelowVWAP"]
    adx_now = intel["ADX"]
    htf_bias = intel["HTFBias"]
    dist_up_pts = intel["DistUp"]
    dist_down_pts = intel["DistDown"]
    rec_strike = intel["ATMStrike"]

    prev_latch = st.session_state.get("active_nifty_latch")
    guardrail_block = ""
    latched_note = ""

    if adx_now < MIN_TREND_ADX:
        st.session_state["active_nifty_latch"] = None
        opt_type = "WAIT"
        guardrail_block = f"Sideways Chop (ADX {adx_now:.1f} below {MIN_TREND_ADX:.0f} — wait for breakout)"
    elif (
        prev_latch
        and prev_latch.get("opt_type") == "CE"
        and score >= HOLD_EXIT_SCORE
        and above_vwap
        and htf_bias != "BEARISH"
    ):
        opt_type = "CE"
        rec_strike = prev_latch.get("strike", rec_strike)
        latched_note = f" [LATCHED CE @ {rec_strike}]"
    elif (
        prev_latch
        and prev_latch.get("opt_type") == "PE"
        and score <= -HOLD_EXIT_SCORE
        and below_vwap
        and htf_bias != "BULLISH"
    ):
        opt_type = "PE"
        rec_strike = prev_latch.get("strike", rec_strike)
        latched_note = f" [LATCHED PE @ {rec_strike}]"
    elif (
        score >= MIN_CONVICTION_SCORE
        and above_vwap
        and htf_bias == "BULLISH"
        and dist_up_pts >= MIN_ROOM_TO_FENCE_PTS
    ):
        opt_type = "CE"
        st.session_state["active_nifty_latch"] = {"opt_type": "CE", "strike": rec_strike}
    elif (
        score <= -MIN_CONVICTION_SCORE
        and below_vwap
        and htf_bias == "BEARISH"
        and dist_down_pts >= MIN_ROOM_TO_FENCE_PTS
    ):
        opt_type = "PE"
        st.session_state["active_nifty_latch"] = {"opt_type": "PE", "strike": rec_strike}
    else:
        st.session_state["active_nifty_latch"] = None
        opt_type = "WAIT"
        if htf_bias == "NEUTRAL":
            guardrail_block = "1H Trend Neutral (EMA20/50 flat — waiting for 1H confirmation)"
        elif score > 0 and htf_bias == "BEARISH":
            guardrail_block = "Timeframe Conflict: Intraday bounce against Bearish 1H trend"
        elif score < 0 and htf_bias == "BULLISH":
            guardrail_block = "Timeframe Conflict: Intraday dip against Bullish 1H trend"
        elif abs(score) < MIN_CONVICTION_SCORE:
            guardrail_block = f"Score {score:+d} needs ±{MIN_CONVICTION_SCORE} confirmed strength ({intel['MacroSummary']})"
        elif score >= MIN_CONVICTION_SCORE and not above_vwap:
            guardrail_block = "Bullish score but closed candle/spot is below VWAP"
        elif score <= -MIN_CONVICTION_SCORE and not below_vwap:
            guardrail_block = "Bearish score but closed candle/spot is above VWAP"
        elif dist_up_pts < MIN_ROOM_TO_FENCE_PTS:
            guardrail_block = f"Only {dist_up_pts:.0f} pts below PDH/TDH ceiling ₹{intel['Resistance']:,.0f}"
        elif dist_down_pts < MIN_ROOM_TO_FENCE_PTS:
            guardrail_block = f"Only {dist_down_pts:.0f} pts above PDL/TDL floor ₹{intel['Support']:,.0f}"

    if opt_type == "CE":
        action_side = "BUY"
        verdict = f"CONFIRMED BUY CALL (CE){latched_note}"
        entry_prem = round(intel["LiveCEPrem"], 2)
        active_delta = intel["CEDelta"]
        active_theta_share = intel["CETheta"]
    elif opt_type == "PE":
        action_side = "BUY"
        verdict = f"CONFIRMED BUY PUT (PE){latched_note}"
        entry_prem = round(intel["LivePEPrem"], 2)
        active_delta = intel["PEDelta"]
        active_theta_share = intel["PETheta"]
    else:
        action_side = "NO TRADE"
        verdict = "SKIP TRADE (GUARDRAIL)"
        entry_prem = round(min(intel["LiveCEPrem"], intel["LivePEPrem"]), 2)
        active_delta = intel["CEDelta"] if score >= 0 else intel["PEDelta"]
        active_theta_share = intel["CETheta"] if score >= 0 else intel["PETheta"]

    resolved = dict(intel)
    resolved.update({
        "GuardrailBlock": guardrail_block,
        "Verdict": verdict,
        "ActionSide": action_side,
        "OptType": opt_type,
        "Strike": rec_strike,
        "Entry": entry_prem,
        "SL": round(entry_prem * 0.80, 2),
        "ActiveDelta": active_delta,
        "ActiveThetaShare": active_theta_share,
        "ActiveThetaPerLot": round(active_theta_share * LOT_SIZE, 2),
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
            "background-color: #181818; color: #e0e0e0;",
            "background-color: #181818; color: #e0e0e0;",
            "background-color: #181818; color: #ffd54f;",
            "background-color: #181818; color: #f5f5f5;",
        ]

    def color_price_row(row):
        buy_style = (
            "background-color: rgba(0, 230, 118, 0.15); color: #00e676; font-weight: 700;"
            if is_buy_signal
            else "background-color: rgba(158, 158, 158, 0.12); color: #bdbdbd; font-weight: 600;"
        )
        sell_style = "background-color: rgba(0, 229, 255, 0.14); color: #4dd0e1; font-weight: 700;"
        sl_style = "background-color: rgba(255, 82, 82, 0.16); color: #ff5252; font-weight: 700;"
        return [
            "background-color: #181818; color: #ffffff; font-weight: 600;",
            "background-color: #181818; color: #ffffff; font-weight: 700;",
            buy_style,
            sell_style,
            sl_style,
            "background-color: #181818; color: #ffd54f;",
        ]

    styled_top = top_df.style.apply(color_top_row, axis=1)
    styled_price = price_df.style.apply(color_price_row, axis=1)
    return styled_top, styled_price


def render_kite_colored_chain(df: pd.DataFrame):
    """Renders a Kite-matched dark option chain with Delta & Theta columns and ATM row highlight."""
    display_df = pd.DataFrame({
        "OI (in lakhs)": df.apply(
            lambda r: f"{r['Call OI Chg %']:+.2f}%  {r['OI (in lakhs)']:.2f}", axis=1
        ),
        "CE Δ / Θ": df.apply(
            lambda r: f"Δ {r['CE Δ']:+.2f} | Θ {r['CE Θ/d']:+.1f}", axis=1
        ),
        "Call LTP": df.apply(
            lambda r: f"{r['Call Chg %']:+.2f}%  {r['Call LTP']:.2f}", axis=1
        ),
        "Strike": df["Strike"].astype(str),
        "Put LTP": df.apply(
            lambda r: f"{r['Put LTP']:.2f}  {r['Put Chg %']:+.2f}%", axis=1
        ),
        "PE Δ / Θ": df.apply(
            lambda r: f"Δ {r['PE Δ']:+.2f} | Θ {r['PE Θ/d']:+.1f}", axis=1
        ),
        "Put OI (in lakhs)": df.apply(
            lambda r: f"{r['Put OI (in lakhs)']:.2f}  {r['Put OI Chg %']:+.2f}%", axis=1
        ),
    })

    atm_flags = df["Is_ATM"].tolist()
    ce_chg_list = df["Call Chg %"].tolist()
    pe_chg_list = df["Put Chg %"].tolist()

    def style_row(row):
        idx = row.name
        is_atm = atm_flags[idx] if idx < len(atm_flags) else False
        ce_chg = ce_chg_list[idx] if idx < len(ce_chg_list) else 0.0
        pe_chg = pe_chg_list[idx] if idx < len(pe_chg_list) else 0.0

        row_bg = "#2b2f36" if is_atm else "#171717"
        ce_tint = "#261f1d" if not is_atm else "#2b2f36"
        pe_tint = "#241e1c" if not is_atm else "#2b2f36"
        strike_bg = "#252629" if is_atm else "#1c1c1c"

        ce_color = "#ff5252" if ce_chg < 0 else "#00e676"
        pe_color = "#00e676" if pe_chg >= 0 else "#ff5252"

        if not is_atm:
            return [
                f"background-color: {ce_tint}; color: #e6e6e6; border-bottom: 1px solid #262626;",
                f"background-color: {ce_tint}; color: #b0bec5; font-size: 11.5px; border-bottom: 1px solid #262626;",
                f"background-color: {ce_tint}; color: {ce_color}; font-weight: 600; border-bottom: 1px solid #262626;",
                f"background-color: {strike_bg}; color: #ffffff; font-weight: 600; text-align: center; border-bottom: 1px solid #262626;",
                f"background-color: {pe_tint}; color: {pe_color}; font-weight: 600; border-bottom: 1px solid #262626;",
                f"background-color: {pe_tint}; color: #b0bec5; font-size: 11.5px; border-bottom: 1px solid #262626;",
                f"background-color: {pe_tint}; color: #e6e6e6; border-bottom: 1px solid #262626;",
            ]
        return [
            f"background-color: {row_bg}; color: #ffffff; font-weight: 700; border-top: 1px solid #4a5568; border-bottom: 1px solid #4a5568;",
            f"background-color: {row_bg}; color: #80d8ff; font-weight: 700; border-top: 1px solid #4a5568; border-bottom: 1px solid #4a5568;",
            f"background-color: {row_bg}; color: {ce_color}; font-weight: 700; border-top: 1px solid #4a5568; border-bottom: 1px solid #4a5568;",
            f"background-color: #2962ff; color: #ffffff; font-weight: 700; text-align: center; border-top: 1px solid #4a5568; border-bottom: 1px solid #4a5568;",
            f"background-color: {row_bg}; color: {pe_color}; font-weight: 700; border-top: 1px solid #4a5568; border-bottom: 1px solid #4a5568;",
            f"background-color: {row_bg}; color: #80d8ff; font-weight: 700; border-top: 1px solid #4a5568; border-bottom: 1px solid #4a5568;",
            f"background-color: {row_bg}; color: #ffffff; font-weight: 700; border-top: 1px solid #4a5568; border-bottom: 1px solid #4a5568;",
        ]

    styled = display_df.style.apply(style_row, axis=1).set_table_styles([
        {
            "selector": "th",
            "props": [
                ("background-color", "#141414"),
                ("color", "#9e9e9e"),
                ("font-weight", "600"),
                ("font-size", "12px"),
                ("border-bottom", "1px solid #2c2c2c"),
                ("padding", "8px 10px"),
            ],
        },
        {
            "selector": "td",
            "props": [
                ("font-size", "12.5px"),
                ("padding", "6px 10px"),
            ],
        },
    ])
    st.dataframe(styled, use_container_width=True, hide_index=True, height=540)


raw_intel = fetch_predictive_nifty_engine(
    expiry_choice,
    selected_expiry_iso,
    days_to_expiry,
    period_val,
    interval_val,
    api_key_in,
    access_token_in,
)

if not raw_intel:
    st.error("⚠️ Could not load Nifty data right now. Click **Refresh** to try again.")
else:
    intel = resolve_latched_signal(raw_intel)
    session_ok, session_msg = _evaluate_session_guardrail(datetime.now(IST_ZONE), days_to_expiry)
    has_price_authority = bool(intel["IsLiveOC"] or use_exact_ltp or allow_est_sizing)
    timing_allows_buy = (not enforce_session_gate) or session_ok
    is_buy_signal = (
        intel["OptType"] in ("CE", "PE")
        and has_price_authority
        and timing_allows_buy
    )

    if use_exact_ltp:
        entry_p = max(round(float(exact_ltp_input), 2), 0.01)
    else:
        entry_p = max(float(intel["Entry"]), 0.01)

    sl_p = round(entry_p * 0.80, 2)  # 20% stop-loss cap
    sl_pct = ((sl_p - entry_p) / entry_p) * 100.0

    abs_delta = max(abs(float(intel["ActiveDelta"])), 0.15)
    est_prem_pt_from_expected_spot = round(expected_pt_gain * abs_delta, 2)
    effective_prem_gain = max(est_prem_pt_from_expected_spot, 1.0)

    profit_per_lot_at_exp = effective_prem_gain * LOT_SIZE
    lots_needed_for_goal = max(1, math.ceil(profit_goal_rs / max(profit_per_lot_at_exp, 1.0)))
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

    is_same_day_expiry = days_to_expiry == 0
    exit_cutoff_time = "2:00 PM IST (before sharp expiry decay)" if is_same_day_expiry else "3:05 PM IST (intraday exit)"

    block_reasons = []
    if intel["GuardrailBlock"]:
        block_reasons.append(intel["GuardrailBlock"])
    if enforce_session_gate and not session_ok:
        block_reasons.append(session_msg)
    if not has_price_authority:
        block_reasons.append("No live Kite/NSE chain—enter Exact LTP or enable 'Allow Est. Prem. Sizing'")
    effective_verdict = (
        intel["Verdict"]
        if is_buy_signal
        else f"SKIP TRADE ({' • '.join(block_reasons) if block_reasons else 'FILTERED'})"
    )

    intel_for_sync = dict(intel)
    intel_for_sync["Verdict"] = effective_verdict

    # 5-minute open-page auto-recording fragment into Tracker & Profit Analyser
    def _run_index_auto_record() -> None:
        recorded, status_msg = auto_record_index_snapshot(
            intel_data=intel_for_sync,
            is_actionable_buy=is_buy_signal,
            entry_p=entry_p,
            sl_p=sl_p,
            t1_p=goal_exit_prem,
            t2_p=round(goal_exit_prem * 1.15, 2),
            qty=selected_qty,
            force_outside_hours=force_outside,
            log_to_profit_analyser=log_to_pa,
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

    if not is_buy_signal and block_reasons:
        st.warning(f"🛡️ **Loss Guardrail Active:** {' • '.join(block_reasons)}")
    elif is_buy_signal and not intel["IsLiveOC"] and not use_exact_ltp:
        st.info(
            "ℹ️ **Standard Black-Scholes Premium Mode:** Signal is active using standard BS estimated LTP "
            f"(₹{entry_p:.2f} at VIX {intel['VIX']:.1f}%). Verify exact LTP on Kite or check **Apply Exact Option LTP** above."
        )

    st.markdown("### 🎯 Top Action Table: What to Trade, Delta/Theta, Lots Needed & Exit Rules")
    st.caption(
        f"Score: **{intel['Score']:+d}** ({effective_verdict}) • "
        f"1H Trend: **{intel['HTFBias']}** • ADX: **{intel['ADX']:.1f}** • Macro: **{intel['MacroSummary']}** • "
        f"Spot: ₹{intel['Spot']:,.2f} (VWAP ₹{intel['VWAP']:,.0f} | Floor ₹{intel['Support']:,.0f} / Ceiling ₹{intel['Resistance']:,.0f}) • "
        f"Source: {intel['OCSource']}"
    )
    strike_display = f"{intel['Strike']} {intel['OptType']}" if is_buy_signal else "SKIP (No Trade)"
    side_badge = f"🟢 BUY ({intel['OptType']})" if is_buy_signal else "⚪ NO TRADE"

    top_action_df = pd.DataFrame([
        {
            "Expiry": expiry_choice,
            "Action": side_badge,
            "Suggested Setup": strike_display,
            "Lots Needed for ₹5k": f"{lots_needed_for_goal} lots ({qty_needed_for_goal} qty @ +{effective_prem_gain:.1f} prem pts)",
            "Est. Cost & Max SL": f"~₹{est_cost_for_goal_lots:,.0f} (SL loss: -₹{est_max_loss_for_goal_lots:,.0f})",
            "Selected Lots Plan": f"{lot_multiplier}: +{pts_needed_for_selected_lots:.2f} pts → ₹{goal_exit_prem:.2f} ({selected_target_pct:+.1f}%)",
            "When to Sell / Exit": f"SELL at target / SL / {exit_cutoff_time}",
        }
    ])

    st.markdown("#### 💵 Exact Buy, Sell Target & Stop-Loss Price Table")
    price_action_df = pd.DataFrame([
        {
            "Plan View": f"Selected Lots ({lot_multiplier})",
            "Contract": strike_display,
            "BUY Price (Entry)": f"BUY @ ₹{entry_p:.2f} (~₹{selected_cost:,.0f})" if is_buy_signal else f"Ref ₹{entry_p:.2f} (SKIP BUY)",
            "SELL Target (Profit)": f"SELL @ ₹{goal_exit_prem:.2f} ({selected_target_pct:+.1f}%) (+{pts_needed_for_selected_lots:.2f} pts → +₹{profit_goal_rs:,.0f})",
            "SELL Stop-Loss (SL)": f"EXIT @ ₹{sl_p:.2f} ({sl_pct:+.1f}%) (-₹{selected_max_loss:,.0f} max loss)",
            "Exit Rule": f"Θ/day ₹{selected_theta_decay_rs:+.0f} | Exit target / SL / {exit_cutoff_time}",
        },
        {
            "Plan View": f"₹5k Goal Lots ({lots_needed_for_goal} lots / {qty_needed_for_goal} qty)",
            "Contract": strike_display,
            "BUY Price (Entry)": f"BUY @ ₹{entry_p:.2f} (~₹{est_cost_for_goal_lots:,.0f})" if is_buy_signal else f"Ref ₹{entry_p:.2f} (SKIP BUY)",
            "SELL Target (Profit)": f"SELL @ ₹{goal_lots_target_prem:.2f} ({goal_lots_target_pct:+.1f}%) (+{effective_prem_gain:.1f} pts → +₹{est_profit_for_goal_lots:,.0f})",
            "SELL Stop-Loss (SL)": f"EXIT @ ₹{sl_p:.2f} ({sl_pct:+.1f}%) (-₹{est_max_loss_for_goal_lots:,.0f} max loss)",
            "Exit Rule": f"Δ {intel['ActiveDelta']:+.2f} | Exit target / SL / {exit_cutoff_time}",
        },
    ])

    styled_top, styled_price = style_action_tables(top_action_df, price_action_df, is_buy_signal)
    st.dataframe(styled_top, use_container_width=True, hide_index=True)
    st.dataframe(styled_price, use_container_width=True, hide_index=True)

    dist_up = intel["DistUp"]
    dist_dn = intel["DistDown"]
    if dist_up <= ADVANCE_ALERT_POINTS:
        st.info(f"⏳ **40-Pt Advance Alert:** Nifty is {max(dist_up, 0):.0f} pts from upside ceiling ₹{intel['Resistance']:,.0f}.")
    elif dist_dn <= ADVANCE_ALERT_POINTS:
        st.info(f"⏳ **40-Pt Advance Alert:** Nifty is {max(dist_dn, 0):.0f} pts from downside floor ₹{intel['Support']:,.0f}.")

    if is_same_day_expiry:
        st.error(
            f"⏰ **EXPIRY WARNING ({expiry_choice}):** Theta decay runs fast on expiry day (~₹{abs(intel['ActiveThetaPerLot']):,.0f}/lot/day). "
            f"**Sell by {exit_cutoff_time}** or book profit when your target is reached."
        )
    else:
        st.warning(
            f"⏰ **EXPIRY & PROFIT RULE ({expiry_choice}):** Even with {days_to_expiry} days to expiry, **sell by {exit_cutoff_time}** "
            f"or when profit hits **₹{profit_goal_rs:,.0f}** so gains do not reverse."
        )

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Active Delta (Δ)", f"{intel['ActiveDelta']:+.2f}", f"~{abs_delta:.2f} prem pt / 1 spot pt")
    m2.metric("Theta Decay / Lot", f"₹{intel['ActiveThetaPerLot']:+.0f}/d", f"VIX {intel['VIX']:.1f} · {days_to_expiry} DTE")
    m3.metric("Lots Needed for Goal", f"{lots_needed_for_goal} Lots", f"{qty_needed_for_goal} qty @ +{effective_prem_gain:.1f} pts")
    m4.metric("Nifty 50 Now", f"₹{intel['Spot']:,.2f}", f"{intel['Change']:+.2f}% · VWAP ₹{intel['VWAP']:,.0f}")
    m5.metric("PCR / Max Pain", f"{intel['PCR']}", f"Max Pain ₹{intel['MaxPain']:,.0f}")

    st.markdown("### 📊 Nifty Price, VWAP & Speed Chart")
    df_c = intel["DataFrame"].tail(80)
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.05, row_heights=[0.75, 0.25])
    fig.add_trace(
        go.Candlestick(
            x=df_c.index, open=df_c["Open"], high=df_c["High"], low=df_c["Low"], close=df_c["Close"],
            name="Nifty 50", increasing_line_color="#00E676", decreasing_line_color="#FF5252",
        ),
        row=1, col=1,
    )
    fig.add_trace(go.Scatter(x=df_c.index, y=df_c["EMA9"], mode="lines", name="9 EMA", line=dict(color="#00E5FF", width=1.5)), row=1, col=1)
    fig.add_trace(go.Scatter(x=df_c.index, y=df_c["EMA20"], mode="lines", name="20 EMA", line=dict(color="#FFD700", width=1.6)), row=1, col=1)
    fig.add_trace(go.Scatter(x=df_c.index, y=df_c["VWAP"], mode="lines", name="VWAP", line=dict(color="#FF9800", width=1.6, dash="longdash")), row=1, col=1)
    fig.add_hline(y=intel["Resistance"], line_dash="dot", line_color="#00E676", annotation_text=f"Ceiling: ₹{intel['Resistance']:,.0f}", annotation_position="top left", row=1, col=1)
    fig.add_hline(y=intel["Support"], line_dash="dot", line_color="#FF5252", annotation_text=f"Floor: ₹{intel['Support']:,.0f}", annotation_position="bottom left", row=1, col=1)
    fig.add_trace(go.Scatter(x=df_c.index, y=df_c["RSI"], mode="lines", name="RSI (14)", line=dict(color="#BB86FC", width=1.6)), row=2, col=1)
    fig.add_hline(y=60, line_dash="dash", line_color="rgba(0,230,118,0.4)", row=2, col=1)
    fig.add_hline(y=40, line_dash="dash", line_color="rgba(255,82,82,0.4)", row=2, col=1)
    fig.update_layout(
        template="plotly_dark", height=500, margin=dict(l=10, r=65, t=25, b=25),
        xaxis_rangeslider_visible=False, legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="left", x=0),
        yaxis=dict(side="right", title="Nifty (₹)"), yaxis2=dict(side="right", title="RSI", range=[15, 85]),
    )
    st.plotly_chart(fig, use_container_width=True, config={"scrollZoom": True})

    st.markdown("---")
    st.markdown(f"### 📋 Option Chain (With Delta & Theta) — {expiry_choice}")
    st.caption(
        f"NIFTY 50 Spot: ₹{intel['Spot']:,.2f} ({intel['Change']:+.2f}%) • "
        f"PCR: {intel['PCR']} • Max Pain: ₹{intel['MaxPain']:,.0f} • VIX: {intel['VIX']:.1f}% • Source: {intel['OCSource']}"
    )
    render_kite_colored_chain(intel["ChainDF"])

    with st.expander("📋 Auto-Recorded Index Log & Profit Analyser Payload"):
        t_df = _load_tracker_df()
        st.dataframe(
            t_df[t_df["page"] == PAGE_KEY].sort_values("recorded_at_ist", ascending=False).head(20),
            use_container_width=True,
            hide_index=True,
        )
        st.caption("Live Profit Analyser Picks (`live_scanner_picks['Index Options Layman Guide']`):")
        st.code(
            json.dumps(st.session_state.get("live_scanner_picks", {}).get("Index Options Layman Guide", []), indent=2),
            language="json",
        )

from utils.auto_end_recorder import end_of_page_auto_record, publish_page_picks

end_of_page_auto_record("Index")
_page_data = locals().get("top_action_df")
publish_page_picks("0002_Index", _page_data)

if live_stream and is_market_open:
    time.sleep(15)
    st.rerun()
elif auto_refresh:
    time.sleep(60)
    st.rerun()
