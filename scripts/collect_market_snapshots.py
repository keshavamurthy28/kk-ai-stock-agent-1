from __future__ import annotations

from datetime import datetime, time as dt_time
import math
import os
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from scipy.stats import norm
import yfinance as yf

IST_ZONE = ZoneInfo("Asia/Kolkata")
TRACKER_CSV_PATH = Path("data/market_tracker_log.csv")
LOT_SIZE = 65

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


def _five_min_bucket_ist(dt_ist: datetime) -> str:
    floored = (dt_ist.minute // 5) * 5
    return dt_ist.replace(minute=floored, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M")


def _is_market_open_ist(dt_ist: datetime) -> bool:
    return dt_ist.weekday() < 5 and dt_time(9, 15) <= dt_ist.time() <= dt_time(15, 30)


def _compute_bs_delta_theta(
    spot: float,
    strike: float,
    dte_days: int,
    opt_type: str,
    iv_pct: float = 16.0,
    rate: float = 0.065,
) -> tuple[float, float]:
    opt = opt_type.upper()
    sigma = max(float(iv_pct) / 100.0, 0.08)
    t_years = max(float(dte_days), 0.35) / 365.0
    sqrt_t = math.sqrt(t_years)

    if spot <= 0 or strike <= 0:
        return (0.5 if opt == "CE" else -0.5), 0.0

    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t_years) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t

    if opt == "CE":
        delta = float(norm.cdf(d1))
        theta_annual = (
            -(spot * norm.pdf(d1) * sigma) / (2.0 * sqrt_t)
            - rate * strike * math.exp(-rate * t_years) * norm.cdf(d2)
        )
    else:
        delta = float(norm.cdf(d1) - 1.0)
        theta_annual = (
            -(spot * norm.pdf(d1) * sigma) / (2.0 * sqrt_t)
            + rate * strike * math.exp(-rate * t_years) * norm.cdf(-d2)
        )

    theta_day = theta_annual / 365.0
    if dte_days == 0:
        theta_day *= 1.35

    return round(delta, 3), round(theta_day, 2)


def _load_existing_tracker() -> pd.DataFrame:
    if TRACKER_CSV_PATH.exists():
        try:
            df = pd.read_csv(TRACKER_CSV_PATH)
        except Exception:
            df = pd.DataFrame(columns=TRACKER_COLUMNS)
    else:
        df = pd.DataFrame(columns=TRACKER_COLUMNS)

    for col in TRACKER_COLUMNS:
        if col not in df.columns:
            df[col] = None
    return df[TRACKER_COLUMNS]


def _try_kite_spot_and_chain(
    spot_fallback: float,
    vix_pct: float,
) -> dict[str, Any] | None:
    api_key = os.getenv("KITE_API_KEY", "").strip()
    access_token = os.getenv("KITE_ACCESS_TOKEN", "").strip()
    if not api_key or not access_token:
        return None

    try:
        from kiteconnect import KiteConnect

        kite = KiteConnect(api_key=api_key)
        kite.set_access_token(access_token)

        ltp_map = kite.ltp(["NSE:NIFTY 50"])
        spot = float(ltp_map.get("NSE:NIFTY 50", {}).get("last_price") or spot_fallback)

        inst_df = pd.DataFrame(kite.instruments("NFO"))
        if inst_df.empty:
            return {"spot": spot, "pcr": None, "max_pain": None, "source": "Kite_Spot_Only"}

        nifty_opts = inst_df[
            (inst_df["name"] == "NIFTY") & (inst_df["instrument_type"].isin(["CE", "PE"]))
        ].copy()
        if nifty_opts.empty:
            return {"spot": spot, "pcr": None, "max_pain": None, "source": "Kite_Spot_Only"}

        nifty_opts["expiry_date"] = pd.to_datetime(nifty_opts["expiry"]).dt.date
        today_ist = datetime.now(IST_ZONE).date()
        future_exps = sorted(d for d in nifty_opts["expiry_date"].dropna().unique() if d >= today_ist)
        if not future_exps:
            return {"spot": spot, "pcr": None, "max_pain": None, "source": "Kite_Spot_Only"}

        near_exp = future_exps[0]
        dte = max(0, (near_exp - today_ist).days)
        sub = nifty_opts[
            (nifty_opts["expiry_date"] == near_exp)
            & ((nifty_opts["strike"].astype(float) - spot).abs() <= 450.0)
        ]
        if sub.empty:
            return {"spot": spot, "pcr": None, "max_pain": None, "source": "Kite_Spot_Only"}

        symbols = sub["tradingsymbol"].tolist()
        quotes: dict[str, Any] = {}
        for i in range(0, len(symbols), 200):
            batch = [f"NFO:{s}" for s in symbols[i : i + 200]]
            q = kite.quote(batch)
            if isinstance(q, dict):
                quotes.update(q)

        ce_oi_total = 0.0
        pe_oi_total = 0.0
        by_strike: dict[float, dict[str, float]] = {}

        for _, row in sub.iterrows():
            tsym = row["tradingsymbol"]
            strike = float(row["strike"])
            otype = row["instrument_type"]
            q_item = quotes.get(f"NFO:{tsym}", {})
            oi = float(q_item.get("oi", 0.0) or 0.0)
            ltp = float(q_item.get("last_price", 0.0) or 0.0)

            entry = by_strike.setdefault(strike, {"ce_oi": 0.0, "pe_oi": 0.0, "ce_ltp": 0.0, "pe_ltp": 0.0})
            if otype == "CE":
                ce_oi_total += oi
                entry["ce_oi"] = oi
                entry["ce_ltp"] = ltp
            else:
                pe_oi_total += oi
                entry["pe_oi"] = oi
                entry["pe_ltp"] = ltp

        pcr = round(pe_oi_total / ce_oi_total, 2) if ce_oi_total > 0 else 1.0
        strikes_sorted = sorted(by_strike.keys())
        best_pin = float(round(spot / 50.0) * 50.0)
        min_pain = float("inf")
        for pin in strikes_sorted:
            pain = 0.0
            for k, vals in by_strike.items():
                if pin > k:
                    pain += (pin - k) * vals["pe_oi"]
                elif pin < k:
                    pain += (k - pin) * vals["ce_oi"]
            if pain < min_pain:
                min_pain = pain
                best_pin = pin

        atm_strike = int(round(spot / 50.0) * 50.0)
        atm_vals = by_strike.get(float(atm_strike), {"ce_ltp": 85.0, "pe_ltp": 85.0})
        return {
            "spot": spot,
            "pcr": pcr,
            "max_pain": best_pin,
            "atm_strike": atm_strike,
            "dte": dte,
            "ce_ltp": atm_vals.get("ce_ltp") or 85.0,
            "pe_ltp": atm_vals.get("pe_ltp") or 85.0,
            "vix": vix_pct,
            "source": f"Kite_Cron_{near_exp.isoformat()}",
        }
    except Exception:
        return None


def collect_snapshots(force_outside_hours: bool = False) -> int:
    now_ist = datetime.now(IST_ZONE)
    if not force_outside_hours and not _is_market_open_ist(now_ist):
        print(f"[SKIP] Outside market hours (09:15-15:30 IST). Current IST: {now_ist:%Y-%m-%d %H:%M:%S}")
        return 0

    nifty = yf.Ticker("^NSEI")
    df_n = nifty.history(period="5d", interval="15m", auto_adjust=True)
    if df_n is None or df_n.empty or len(df_n) < 2:
        print("[WARN] Could not fetch ^NSEI history.")
        return 0

    vix = yf.Ticker("^INDIAVIX")
    df_v = vix.history(period="2d", interval="1d", auto_adjust=True)
    vix_val = float(df_v["Close"].iloc[-1]) if df_v is not None and not df_v.empty else 16.0

    spot = float(df_n["Close"].iloc[-1])
    prev_close = float(df_n["Close"].iloc[-2])
    chg_pct = round(((spot - prev_close) / prev_close) * 100.0, 2) if prev_close else 0.0

    ema9 = float(df_n["Close"].ewm(span=9, adjust=False).mean().iloc[-1])
    ema20 = float(df_n["Close"].ewm(span=20, adjust=False).mean().iloc[-1])
    typical = (df_n["High"] + df_n["Low"] + df_n["Close"]) / 3.0
    vwap = float(typical.rolling(20, min_periods=1).mean().iloc[-1])
    above_vwap = spot > vwap

    kite_info = _try_kite_spot_and_chain(spot_fallback=spot, vix_pct=vix_val)
    if kite_info:
        spot = float(kite_info["spot"])
        pcr = kite_info.get("pcr")
        max_pain = kite_info.get("max_pain")
        atm_strike = int(kite_info.get("atm_strike", round(spot / 50.0) * 50.0))
        dte = int(kite_info.get("dte", 5))
        ce_prem = float(kite_info.get("ce_ltp", 85.0))
        pe_prem = float(kite_info.get("pe_ltp", 85.0))
        src_tag = str(kite_info.get("source", "Kite_Cron"))
    else:
        pcr = None
        max_pain = float(round(spot / 100.0) * 100.0)
        atm_strike = int(round(spot / 50.0) * 50.0)
        dte = 5
        ce_prem = 85.0
        pe_prem = 85.0
        src_tag = "YFinance_Cron"

    if ema9 > ema20 and above_vwap:
        opt_type = "CE"
        entry = round(ce_prem, 2)
        delta, theta_share = _compute_bs_delta_theta(spot, float(atm_strike), dte, "CE", iv_pct=vix_val)
        verdict = f"BUY CALL (CE) | Δ {delta:+.2f} | Θ/lot ₹{theta_share * LOT_SIZE:+.0f}/d"
    elif ema9 < ema20 and (not above_vwap):
        opt_type = "PE"
        entry = round(pe_prem, 2)
        delta, theta_share = _compute_bs_delta_theta(spot, float(atm_strike), dte, "PE", iv_pct=vix_val)
        verdict = f"BUY PUT (PE) | Δ {delta:+.2f} | Θ/lot ₹{theta_share * LOT_SIZE:+.0f}/d"
    else:
        opt_type = "WAIT"
        entry = round(min(ce_prem, pe_prem), 2)
        verdict = "WAIT / MIXED VWAP-EMA"

    sl = round(entry * 0.80, 2)
    t1 = round(entry * 1.30, 2)
    t2 = round(entry * 1.65, 2)

    bucket = _five_min_bucket_ist(now_ist)
    ts_str = now_ist.strftime("%Y-%m-%d %H:%M:%S")

    candidate_rows: list[dict[str, Any]] = [
        {
            "recorded_at_ist": ts_str,
            "bucket_ist": bucket,
            "page": "0001_Index_Options_Alpha_Sniper",
            "category": "Index & Options",
            "symbol": f"NIFTY_{atm_strike}_{opt_type}",
            "ltp": round(spot, 2),
            "change_pct": chg_pct,
            "pcr": pcr,
            "max_pain": max_pain,
            "verdict": verdict,
            "strike": atm_strike,
            "opt_type": opt_type,
            "entry": entry,
            "sl": sl,
            "t1": t1,
            "t2": t2,
            "trigger_status": src_tag,
        },
        {
            "recorded_at_ist": ts_str,
            "bucket_ist": bucket,
            "page": "0002_Index",
            "category": "Index & Options",
            "symbol": f"NIFTY_{atm_strike}_{opt_type}",
            "ltp": round(spot, 2),
            "change_pct": chg_pct,
            "pcr": pcr,
            "max_pain": max_pain,
            "verdict": verdict,
            "strike": atm_strike,
            "opt_type": opt_type,
            "entry": entry,
            "sl": sl,
            "t1": t1,
            "t2": t2,
            "trigger_status": src_tag,
        },
    ]

    df = _load_existing_tracker()
    existing_keys = set(
        zip(
            df["bucket_ist"].astype(str),
            df["page"].astype(str),
            df["symbol"].astype(str),
        )
    )

    to_add = []
    for r in candidate_rows:
        key = (str(r["bucket_ist"]), str(r["page"]), str(r["symbol"]))
        if key not in existing_keys:
            existing_keys.add(key)
            to_add.append(r)

    if not to_add:
        print(f"[INFO] Rows already present for bucket {bucket} IST.")
        return 0

    updated = pd.concat([df, pd.DataFrame(to_add, columns=TRACKER_COLUMNS)], ignore_index=True)
    TRACKER_CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    updated.to_csv(TRACKER_CSV_PATH, index=False)
    print(f"[OK] Appended {len(to_add)} row(s) for {bucket} IST to {TRACKER_CSV_PATH}.")
    return len(to_add)


if __name__ == "__main__":
    force_flag = os.getenv("FORCE_OUTSIDE_HOURS", "false").strip().lower() in ("1", "true", "yes")
    collect_snapshots(force_outside_hours=force_flag)
