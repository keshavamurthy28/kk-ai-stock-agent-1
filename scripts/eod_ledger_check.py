from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

IST = ZoneInfo("Asia/Kolkata")
LEDGER_PATH = Path("data/profit_analyser_ledger.json")


def _is_option_symbol(sym: str) -> bool:
    s = str(sym or "").upper().strip()
    return s.endswith("_CE") or s.endswith("_PE") or s.endswith("CE") or s.endswith("PE")


def _fetch_intraday_hlc(symbols: list[str]) -> dict[str, dict[str, float]]:
    """Returns {'SYMBOL': {'high': float, 'low': float, 'close': float}} for today's NSE session."""
    result: dict[str, dict[str, float]] = {}
    equities = sorted({s.upper().strip() for s in symbols if s and not _is_option_symbol(s)})
    if not equities:
        return result

    yf_tickers = [s if (s.endswith(".NS") or s.endswith(".BO") or s.startswith("^")) else f"{s}.NS" for s in equities]
    try:
        df = yf.download(yf_tickers, period="1d", interval="5m", progress=False, threads=True)
        if df.empty:
            return result

        if len(equities) == 1:
            sym = equities[0]
            hi = float(df["High"].dropna().max())
            lo = float(df["Low"].dropna().min())
            cl = float(df["Close"].dropna().iloc[-1])
            result[sym] = {"high": round(hi, 2), "low": round(lo, 2), "close": round(cl, 2)}
        else:
            for raw_sym, yf_sym in zip(equities, yf_tickers):
                if yf_sym in df["Close"].columns:
                    hi_s = df["High"][yf_sym].dropna()
                    lo_s = df["Low"][yf_sym].dropna()
                    cl_s = df["Close"][yf_sym].dropna()
                    if not cl_s.empty:
                        result[raw_sym] = {
                            "high": round(float(hi_s.max()), 2),
                            "low": round(float(lo_s.min()), 2),
                            "close": round(float(cl_s.iloc[-1]), 2),
                        }
    except Exception as exc:
        print(f"Warning fetching yfinance data: {exc}")

    return result


def main() -> None:
    if not LEDGER_PATH.exists():
        print("No ledger file found at data/profit_analyser_ledger.json. Exiting.")
        return

    trades: list[dict[str, Any]] = json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
    if not isinstance(trades, list) or not trades:
        print("Ledger is empty. Nothing to check.")
        return

    open_syms = [
        str(t.get("symbol", "")).upper().strip()
        for t in trades
        if str(t.get("status", "")).upper() in ("OPEN", "AUTO_TRACKED")
    ]
    hlc_map = _fetch_intraday_hlc(open_syms)
    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    updated = 0

    for t in trades:
        status = str(t.get("status", "OPEN")).upper()
        if status not in ("OPEN", "AUTO_TRACKED"):
            continue

        sym = str(t.get("symbol", "")).upper().strip()
        if sym not in hlc_map:
            continue

        entry = float(t.get("entry") or 0.0)
        sl = float(t.get("sl") or 0.0)
        t1 = float(t.get("t1") or 0.0)
        t2 = float(t.get("t2") or 0.0)
        if entry <= 0:
            continue

        side = str(t.get("side", "BUY")).upper()
        is_short = "SELL" in side or "SHORT" in side

        day_high = hlc_map[sym]["high"]
        day_low = hlc_map[sym]["low"]
        day_close = hlc_map[sym]["close"]

        t["last_observed_px"] = day_close
        t["max_seen_px"] = max(float(t.get("max_seen_px") or entry), day_high)
        t["min_seen_px"] = min(float(t.get("min_seen_px") or entry), day_low)
        t["last_checked_ist"] = now_str

        if not is_short:
            if sl > 0 and day_low <= sl and not t.get("t1_hit"):
                t["sl_hit"] = True
                t["status"] = "SL_HIT"
                t["target_status"] = "SL_BREACHED"
                t["exit_price"] = sl
                updated += 1
            elif t2 > 0 and day_high >= t2:
                t["t1_hit"] = True
                t["t2_hit"] = True
                t["status"] = "T2_HIT"
                t["target_status"] = "T2_TARGET_HIT"
                t["exit_price"] = t2
                updated += 1
            elif t1 > 0 and day_high >= t1:
                t["t1_hit"] = True
                t["status"] = "T1_HIT"
                t["target_status"] = "T1_TARGET_HIT"
                t["exit_price"] = t1
                updated += 1
        else:
            if sl > 0 and day_high >= sl and not t.get("t1_hit"):
                t["sl_hit"] = True
                t["status"] = "SL_HIT"
                t["target_status"] = "SL_BREACHED"
                t["exit_price"] = sl
                updated += 1
            elif t2 > 0 and day_low <= t2:
                t["t1_hit"] = True
                t["t2_hit"] = True
                t["status"] = "T2_HIT"
                t["target_status"] = "T2_TARGET_HIT"
                t["exit_price"] = t2
                updated += 1
            elif t1 > 0 and day_low <= t1:
                t["t1_hit"] = True
                t["status"] = "T1_HIT"
                t["target_status"] = "T1_TARGET_HIT"
                t["exit_price"] = t1
                updated += 1

    LEDGER_PATH.write_text(json.dumps(trades, indent=2, default=str), encoding="utf-8")
    print(f"EOD Ledger Check complete at {now_str} IST. Updated {updated} setups.")


if __name__ == "__main__":
    main()
