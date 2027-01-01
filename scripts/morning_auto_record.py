from __future__ import annotations

from datetime import datetime, time as dt_time
import json
import os
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yfinance as yf

IST_ZONE = ZoneInfo("Asia/Kolkata")
LEDGER_JSON_PATH = Path("data/profit_analyser_ledger.json")
TRACKER_CSV_PATH = Path("data/market_tracker_log.csv")
LOT_SIZE = 65

DEFAULT_WATCHLIST = [
    "RELIANCE",
    "HDFCBANK",
    "ICICIBANK",
    "KOTAKBANK",
    "BAJFINANCE",
    "BHARTIARTL",
    "TITAN",
    "BHEL",
    "HEROMOTOCO",
    "ADANIGREEN",
    "BSE",
    "INFY",
    "TCS",
    "SBIN",
    "AXISBANK",
    "LT",
    "ITC",
    "MARUTI",
    "TATAMOTORS",
    "SUNPHARMA",
]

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


def _is_market_open_ist(dt_ist: datetime) -> bool:
    return dt_ist.weekday() < 5 and dt_time(9, 15) <= dt_ist.time() <= dt_time(15, 30)


def _score_intraday_symbol(sym: str, df: pd.DataFrame) -> dict[str, Any] | None:
    if df is None or df.empty or len(df) < 22:
        return None

    d = df[["Open", "High", "Low", "Close", "Volume"]].dropna().copy()
    if len(d) < 22:
        return None

    d["date"] = d.index.tz_convert(IST_ZONE).date if d.index.tz is not None else d.index.date
    d["ema9"] = d["Close"].ewm(span=9, adjust=False).mean()
    d["ema21"] = d["Close"].ewm(span=21, adjust=False).mean()

    delta = d["Close"].diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    d["rsi"] = 100 - 100 / (1 + gain / loss.replace(0, np.nan))

    tr = pd.concat(
        [
            d["High"] - d["Low"],
            (d["High"] - d["Close"].shift()).abs(),
            (d["Low"] - d["Close"].shift()).abs(),
        ],
        axis=1,
    ).max(axis=1)
    d["atr"] = tr.rolling(14).mean()

    tp = (d["High"] + d["Low"] + d["Close"]) / 3.0
    cum_vol = d["Volume"].groupby(d["date"]).cumsum().replace(0, np.nan)
    d["vwap"] = (tp * d["Volume"]).groupby(d["date"]).cumsum() / cum_vol
    d["vol_ratio"] = d["Volume"] / d["Volume"].rolling(20).mean().replace(0, np.nan)

    latest_day = d["date"].iloc[-1]
    today_df = d[d["date"] == latest_day]
    if today_df.empty:
        return None

    orh = float(today_df["High"].iloc[:3].max())
    orl = float(today_df["Low"].iloc[:3].min())
    last = today_df.iloc[-1]

    close = float(last["Close"])
    atr = float(last["atr"]) if pd.notna(last["atr"]) else close * 0.01
    rsi = float(last["rsi"]) if pd.notna(last["rsi"]) else 50.0
    vwap = float(last["vwap"]) if pd.notna(last["vwap"]) else close
    vol_ratio = float(last["vol_ratio"]) if pd.notna(last["vol_ratio"]) else 1.0

    bull = (
        int(close > vwap)
        + int(float(last["ema9"]) > float(last["ema21"]))
        + int(55 <= rsi <= 72)
        + int(vol_ratio > 1.5)
        + int(close > orh)
    )
    bear = (
        int(close < vwap)
        + int(float(last["ema9"]) < float(last["ema21"]))
        + int(28 <= rsi <= 45)
        + int(vol_ratio > 1.5)
        + int(close < orl)
    )

    score = bull if bull >= bear else -bear
    if abs(score) < 3 or atr <= 0:
        return None

    side = "BUY" if score > 0 else "SELL"
    risk = atr * 1.5
    if side == "BUY":
        sl = round(close - risk, 2)
        t1 = round(close + risk * 1.5, 2)
        t2 = round(close + risk * 2.5, 2)
    else:
        sl = round(close + risk, 2)
        t1 = round(close - risk * 1.5, 2)
        t2 = round(close - risk * 2.5, 2)

    return {
        "symbol": sym,
        "side": side,
        "score": abs(score),
        "entry": round(close, 2),
        "sl": sl,
        "t1": t1,
        "t2": t2,
        "rsi": round(rsi, 1),
        "vol_ratio": round(vol_ratio, 2),
    }


def _scan_morning_equities(top_n: int = 5) -> list[dict[str, Any]]:
    tickers = [f"{s}.NS" for s in DEFAULT_WATCHLIST]
    try:
        raw = yf.download(tickers, period="5d", interval="5m", group_by="ticker", progress=False, threads=True)
    except Exception as exc:
        print(f"[WARN] Equity batch download failed: {exc}")
        return []

    if raw is None or raw.empty:
        return []

    scored: list[dict[str, Any]] = []
    for sym, yf_sym in zip(DEFAULT_WATCHLIST, tickers):
        try:
            sub = raw[yf_sym] if isinstance(raw.columns, pd.MultiIndex) and yf_sym in raw.columns.get_level_values(0) else pd.DataFrame()
            res = _score_intraday_symbol(sym, sub)
            if res:
                scored.append(res)
        except Exception:
            continue

    scored.sort(key=lambda r: (r["score"], r["vol_ratio"]), reverse=True)
    return scored[:top_n]


def _scan_morning_nifty() -> dict[str, Any] | None:
    try:
        df_n = yf.Ticker("^NSEI").history(period="5d", interval="15m", auto_adjust=True)
    except Exception:
        return None
    if df_n is None or df_n.empty or len(df_n) < 20:
        return None

    spot = float(df_n["Close"].iloc[-1])
    ema9 = float(df_n["Close"].ewm(span=9, adjust=False).mean().iloc[-1])
    ema20 = float(df_n["Close"].ewm(span=20, adjust=False).mean().iloc[-1])
    typical = (df_n["High"] + df_n["Low"] + df_n["Close"]) / 3.0
    vwap = float(typical.rolling(20, min_periods=1).mean().iloc[-1])
    atm_strike = int(round(spot / 50.0) * 50.0)

    if ema9 > ema20 and spot > vwap:
        opt_type = "CE"
    elif ema9 < ema20 and spot < vwap:
        opt_type = "PE"
    else:
        return None

    entry = 100.0
    return {
        "symbol": f"NIFTY_{atm_strike}_{opt_type}",
        "side": "BUY",
        "entry": entry,
        "sl": round(entry * 0.80, 2),
        "t1": round(entry * 1.30, 2),
        "t2": round(entry * 1.65, 2),
        "spot": round(spot, 2),
        "notes": f"Morning headless NIFTY {opt_type} signal @ spot {spot:.2f}",
    }


def _load_ledger() -> list[dict[str, Any]]:
    if LEDGER_JSON_PATH.exists():
        try:
            data = json.loads(LEDGER_JSON_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass
    return []


def _append_to_tracker_csv(rows: list[dict[str, Any]], now_ist: datetime) -> None:
    if not rows:
        return
    bucket = now_ist.strftime("%Y-%m-%d %H:%M")
    ts_str = now_ist.strftime("%Y-%m-%d %H:%M:%S")
    csv_rows = [
        {
            "recorded_at_ist": ts_str,
            "bucket_ist": bucket,
            "page": r["source_page"],
            "category": "MORNING_AUTO_CRON",
            "symbol": r["symbol"],
            "ltp": r["entry"],
            "change_pct": 0.0,
            "pcr": None,
            "max_pain": None,
            "verdict": r["side"],
            "strike": None,
            "opt_type": None,
            "entry": r["entry"],
            "sl": r["sl"],
            "t1": r["t1"],
            "t2": r["t2"],
            "trigger_status": "Morning_Auto_Cron",
        }
        for r in rows
    ]

    if TRACKER_CSV_PATH.exists():
        try:
            old_df = pd.read_csv(TRACKER_CSV_PATH)
        except Exception:
            old_df = pd.DataFrame(columns=TRACKER_COLUMNS)
    else:
        old_df = pd.DataFrame(columns=TRACKER_COLUMNS)

    for col in TRACKER_COLUMNS:
        if col not in old_df.columns:
            old_df[col] = None

    combined = pd.concat([old_df[TRACKER_COLUMNS], pd.DataFrame(csv_rows, columns=TRACKER_COLUMNS)], ignore_index=True)
    combined = combined.drop_duplicates(subset=["bucket_ist", "page", "symbol"], keep="last")
    TRACKER_CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    combined.to_csv(TRACKER_CSV_PATH, index=False)


def run_morning_auto_record(force_outside_hours: bool = False) -> int:
    now_ist = datetime.now(IST_ZONE)
    if not force_outside_hours and not _is_market_open_ist(now_ist):
        print(f"[SKIP] Outside market hours (09:15-15:30 IST). Current IST: {now_ist:%Y-%m-%d %H:%M:%S}")
        return 0

    date_dash = now_ist.strftime("%Y-%m-%d")
    date_tag = now_ist.strftime("%Y%m%d")
    time_tag = now_ist.strftime("%H%M%S")
    ts_str = now_ist.strftime("%Y-%m-%d %H:%M:%S")
    bucket_str = now_ist.strftime("%Y-%m-%d %H:%M")

    trades = _load_ledger()
    existing_today = {
        (
            str(t.get("recorded_at_ist", ""))[:10],
            str(t.get("source_page", "")),
            str(t.get("symbol", "")).upper(),
        )
        for t in trades
    }

    candidates: list[dict[str, Any]] = []

    morning_equities = _scan_morning_equities(top_n=5)
    for pick in morning_equities:
        candidates.append(
            {
                "source_page": "App_And_Profit_Analyser",
                "symbol": pick["symbol"],
                "side": pick["side"],
                "entry": pick["entry"],
                "sl": pick["sl"],
                "t1": pick["t1"],
                "t2": pick["t2"],
                "notes": (
                    f"Morning auto-record | Score {pick['score']}/5 | "
                    f"RSI {pick['rsi']} | RVOL {pick['vol_ratio']}x"
                ),
            }
        )

    for pick in [p for p in morning_equities if p["side"] == "BUY"][:2]:
        entry_p = float(pick["entry"])
        candidates.append(
            {
                "source_page": "0003_Top_2_Stocks_5Pct_Sniper",
                "symbol": pick["symbol"],
                "side": "BUY",
                "entry": entry_p,
                "sl": round(entry_p * 0.975, 2),
                "t1": round(entry_p * 1.020, 2),
                "t2": round(entry_p * 1.050, 2),
                "notes": (
                    f"Top 2 5% Sniper (Morning) | Score {pick['score']}/5 | "
                    f"RSI {pick['rsi']} | RVOL {pick['vol_ratio']}x"
                ),
            }
        )

    nifty_pick = _scan_morning_nifty()
    if nifty_pick:
        candidates.append(
            {
                "source_page": "Home_Dashboard",
                "symbol": nifty_pick["symbol"],
                "side": nifty_pick["side"],
                "entry": nifty_pick["entry"],
                "sl": nifty_pick["sl"],
                "t1": nifty_pick["t1"],
                "t2": nifty_pick["t2"],
                "notes": nifty_pick["notes"],
            }
        )

    added_rows: list[dict[str, Any]] = []
    for c in candidates:
        dedupe_key = (date_dash, c["source_page"], c["symbol"].upper())
        if dedupe_key in existing_today:
            continue
        existing_today.add(dedupe_key)

        row = {
            "trade_id": f"MORN_{date_tag}_{time_tag}_{c['source_page']}_{c['symbol']}",
            "recorded_at_ist": ts_str,
            "bucket_ist": bucket_str,
            "source_page": c["source_page"],
            "symbol": c["symbol"],
            "side": c["side"],
            "qty": LOT_SIZE,
            "entry": c["entry"],
            "sl": c["sl"],
            "t1": c["t1"],
            "t2": c["t2"],
            "last_observed_px": c["entry"],
            "max_seen_px": c["entry"],
            "min_seen_px": c["entry"],
            "t1_hit": False,
            "t2_hit": False,
            "sl_hit": False,
            "target_status": "PENDING_TARGET",
            "status": "AUTO_TRACKED",
            "exit_price": None,
            "notes": c["notes"],
        }
        trades.append(row)
        added_rows.append(row)

    if not added_rows:
        print(f"[INFO] No new morning picks to record at {ts_str} IST.")
        return 0

    LEDGER_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    LEDGER_JSON_PATH.write_text(json.dumps(trades, indent=2, default=str), encoding="utf-8")
    _append_to_tracker_csv(added_rows, now_ist)
    print(f"[OK] Recorded {len(added_rows)} morning setup(s) to {LEDGER_JSON_PATH} at {ts_str} IST.")
    return len(added_rows)


if __name__ == "__main__":
    force_flag = os.getenv("FORCE_OUTSIDE_HOURS", "false").strip().lower() in ("1", "true", "yes")
    run_morning_auto_record(force_outside_hours=force_flag)
