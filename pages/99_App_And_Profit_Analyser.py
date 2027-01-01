from __future__ import annotations

from datetime import datetime, time as dt_time
import io
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
import streamlit.components.v1 as components
import yfinance as yf

from utils.auto_end_recorder import (
    _fetch_ledger_from_github,
    _gh_config,
    _load_ledger_trades,
    _load_tracker_df,
    _merge_trades_by_id,
    _save_ledger_trades,
    canonical_page_name,
    deduplicate_trades_by_bucket,
    end_of_page_auto_record,
    evaluate_target_progress,
)
from utils.market_helpers import batch_download_ohlcv, extract_ticker_df, is_nse_trading_day
from utils.pick_ledger import load_ledger as load_pick_click_ledger

st.set_page_config(
    page_title="Permanent Ledger & Target Accuracy Analyser",
    layout="wide",
)

IST_ZONE = ZoneInfo("Asia/Kolkata")
LEDGER_JSON_PATH = Path("data/profit_analyser_ledger.json")
LOT_SIZE = 65
IGNORE_TOKENS = {"", "NONE", "NAN", "NULL", "WAIT", "SKIP", "NO_TRADE", "NEUTRAL"}
CLOSED_STATUSES = {"T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT", "EOD_CLOSED"}


def _now_ist() -> datetime:
    return datetime.now(IST_ZONE)


def _is_market_open_ist(dt_ist: datetime) -> bool:
    return is_nse_trading_day(dt_ist.date()) and dt_time(9, 15) <= dt_ist.time() <= dt_time(15, 30)


def _is_valid_market_ts(ts_raw: str) -> bool:
    """Returns True only if timestamp falls within NSE market hours (Mon-Fri, 09:15 - 15:30 IST)."""
    clean = str(ts_raw or "").replace(" IST", "").strip()
    ts = pd.to_datetime(clean, errors="coerce")
    if pd.isna(ts):
        return False
    dt_ist = ts.tz_localize(IST_ZONE) if ts.tzinfo is None else ts.tz_convert(IST_ZONE)
    return _is_market_open_ist(dt_ist)


def _safe_float(val: Any, default: float = 0.0) -> float:
    num = pd.to_numeric(val, errors="coerce")
    return float(num) if pd.notna(num) else default


def _safe_int(val: Any, default: int = LOT_SIZE) -> int:
    num = pd.to_numeric(val, errors="coerce")
    return int(num) if pd.notna(num) and num > 0 else default


def _is_option_symbol(sym: str) -> bool:
    s = str(sym or "").upper().strip()
    return s.endswith("_CE") or s.endswith("_PE") or s.endswith("CE") or s.endswith("PE")


def _is_valid_symbol(sym: str) -> bool:
    s = str(sym or "").strip().upper()
    if s in IGNORE_TOKENS or len(s) < 2:
        return False
    if any(bad in s for bad in ("_WAIT", "_SKIP", "NO SIGNAL", "NO TRADE")):
        return False
    return True


def _extract_dt_tokens(ts_raw: str) -> tuple[str, str]:
    """Returns (YYYYMMDD, HHMMSS) tokens so each timestamped trigger gets a unique trade_id."""
    clean = str(ts_raw or "").replace(" IST", "").strip()
    ts = pd.to_datetime(clean, errors="coerce")
    if pd.notna(ts):
        return ts.strftime("%Y%m%d"), ts.strftime("%H%M%S")
    digits = "".join(ch for ch in clean if ch.isdigit())
    date_part = digits[:8] if len(digits) >= 8 else _now_ist().strftime("%Y%m%d")
    time_part = digits[8:14].ljust(6, "0") if len(digits) > 8 else "000000"
    return date_part, time_part


def _parse_ist_str(val: Any) -> pd.Timestamp:
    if val is None or str(val).strip() == "":
        return pd.NaT
    clean_v = str(val).replace(" IST", "").strip()
    ts = pd.to_datetime(clean_v, errors="coerce")
    if pd.isna(ts):
        return pd.NaT
    return ts.tz_localize(IST_ZONE) if ts.tzinfo is None else ts.tz_convert(IST_ZONE)


def _parse_trade_ist_dt(trade: dict[str, Any]) -> pd.Timestamp:
    for field in ("recorded_at_ist", "bucket_ist", "date", "timestamp"):
        ts = _parse_ist_str(trade.get(field))
        if pd.notna(ts):
            return ts
    return pd.NaT


def _compute_hold_span(entry_dt: pd.Timestamp, clear_dt: pd.Timestamp) -> tuple[str, int]:
    """Classifies whether a trade cleared Intraday (0d), Next Day (+1d), or Multi-Day/Weekly (+Nd)."""
    if pd.isna(entry_dt) or pd.isna(clear_dt):
        return "Unresolved", -1
    days_diff = max((clear_dt.date() - entry_dt.date()).days, 0)
    if days_diff == 0:
        return "Same-Day (Intraday)", 0
    if days_diff == 1:
        return "Next-Day (+1d)", 1
    if days_diff <= 7:
        return f"Multi-Day (+{days_diff}d)", days_diff
    return f"Weekly+ (+{days_diff}d)", days_diff


def _reconcile_pending_trades(
    trades: list[dict[str, Any]],
    tracker_df: pd.DataFrame,
    unhit_policy: str = "CLOSE_AT_EOD",
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """
    Replays historical intraday/multi-day candles from each trade's entry timestamp to now.
    - Resolves exact candle timestamp when T2, T1, or SL was breached (even across next day/week).
    - Ensures zero rows remain stuck in 'PENDING' by either closing at latest/EOD price or
      explicitly marking them 'CARRIED_FWD' for multi-day tracking.
    """
    now_dt = _now_ist()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    stats = {"cleared_t1": 0, "cleared_t2": 0, "cleared_sl": 0, "eod_closed": 0, "carried_fwd": 0}

    # Map latest prices from tracker_df as fallback for options
    tracker_px: dict[str, tuple[float, str]] = {}
    if tracker_df is not None and not tracker_df.empty:
        for _, r in tracker_df.iterrows():
            sym = str(r.get("symbol") or r.get("Symbol") or "").strip().upper()
            px = _safe_float(r.get("last_observed_px") or r.get("ltp") or r.get("entry"), 0.0)
            ts_r = str(r.get("recorded_at_ist") or now_str).strip()
            if sym and px > 0:
                if _is_option_symbol(sym) and px > 5000:
                    continue
                tracker_px[sym] = (px, ts_r)

    # Collect equity symbols needing historical candle replay
    pending_indices = [
        i for i, t in enumerate(trades)
        if str(t.get("status", "OPEN")).upper() not in CLOSED_STATUSES
        and str(t.get("status", "OPEN")).upper() != "SKIPPED"
    ]
    if not pending_indices:
        return trades, stats

    eq_syms = sorted({
        str(trades[i].get("symbol", "")).strip().upper()
        for i in pending_indices
        if trades[i].get("symbol") and not _is_option_symbol(str(trades[i].get("symbol", "")))
    })

    hist_candles: dict[str, pd.DataFrame] = {}
    if eq_syms:
        # Determine earliest entry date to fetch enough intraday history (up to 60d of 15m bars)
        earliest_dt = min(
            (_parse_trade_ist_dt(trades[i]) for i in pending_indices),
            default=pd.Timestamp(now_dt),
        )
        days_back = max((now_dt.date() - earliest_dt.date()).days + 2, 5) if pd.notna(earliest_dt) else 5
        period_str = f"{min(days_back, 59)}d"
        interval_str = "5m" if days_back <= 7 else "15m"

        yf_sym_map = {
            (sym if (sym.endswith(".NS") or sym.endswith(".BO") or sym.startswith("^")) else f"{sym}.NS"): sym
            for sym in eq_syms
        }
        try:
            raw_candles = batch_download_ohlcv(yf_sym_map.keys(), period=period_str, interval=interval_str)
        except Exception:
            raw_candles = pd.DataFrame()

        for yf_sym, sym in yf_sym_map.items():
            try:
                df_h = extract_ticker_df(raw_candles, yf_sym)
                if not df_h.empty:
                    idx_tz = df_h.index.tz_localize(IST_ZONE) if df_h.index.tz is None else df_h.index.tz_convert(IST_ZONE)
                    df_h.index = idx_tz
                    hist_candles[sym] = df_h
            except Exception:
                continue

    for i in pending_indices:
        t = trades[i]
        sym = str(t.get("symbol", "")).strip().upper()
        entry_dt = _parse_trade_ist_dt(t)
        entry = _safe_float(t.get("entry"), 0.0)
        sl = _safe_float(t.get("sl"), 0.0)
        t1 = _safe_float(t.get("t1"), 0.0)
        t2 = _safe_float(t.get("t2"), 0.0)
        side = str(t.get("side", "BUY")).upper()
        is_short = "SELL" in side or "SHORT" in side

        resolved = False
        candles = hist_candles.get(sym)
        if candles is not None and not candles.empty and pd.notna(entry_dt):
            sub = candles[candles.index >= entry_dt]
            for bar_ts, bar in sub.iterrows():
                hi = _safe_float(bar.get("High"), entry)
                lo = _safe_float(bar.get("Low"), entry)
                cl = _safe_float(bar.get("Close"), entry)
                bar_str = bar_ts.strftime("%Y-%m-%d %H:%M:%S")

                t["max_seen_px"] = max(_safe_float(t.get("max_seen_px"), entry), hi)
                t["min_seen_px"] = min(_safe_float(t.get("min_seen_px"), entry), lo)
                t["last_observed_px"] = round(cl, 2)

                if not is_short:
                    if sl > 0 and lo <= sl:
                        t.update({
                            "status": "SL_HIT", "sl_hit": True, "target_status": "SL_BREACHED",
                            "exit_price": sl, "cleared_at_ist": bar_str,
                        })
                        stats["cleared_sl"] += 1
                        resolved = True
                        break
                    if t2 > 0 and hi >= t2:
                        t.update({
                            "status": "T2_HIT", "t1_hit": True, "t2_hit": True,
                            "target_status": "T2_TARGET_HIT", "exit_price": t2, "cleared_at_ist": bar_str,
                        })
                        stats["cleared_t2"] += 1
                        resolved = True
                        break
                    if t1 > 0 and hi >= t1:
                        t.update({
                            "status": "T1_HIT", "t1_hit": True,
                            "target_status": "T1_TARGET_HIT", "exit_price": t1, "cleared_at_ist": bar_str,
                        })
                        stats["cleared_t1"] += 1
                        resolved = True
                        break
                else:
                    if sl > 0 and hi >= sl:
                        t.update({
                            "status": "SL_HIT", "sl_hit": True, "target_status": "SL_BREACHED",
                            "exit_price": sl, "cleared_at_ist": bar_str,
                        })
                        stats["cleared_sl"] += 1
                        resolved = True
                        break
                    if t2 > 0 and lo <= t2:
                        t.update({
                            "status": "T2_HIT", "t1_hit": True, "t2_hit": True,
                            "target_status": "T2_TARGET_HIT", "exit_price": t2, "cleared_at_ist": bar_str,
                        })
                        stats["cleared_t2"] += 1
                        resolved = True
                        break
                    if t1 > 0 and lo <= t1:
                        t.update({
                            "status": "T1_HIT", "t1_hit": True,
                            "target_status": "T1_TARGET_HIT", "exit_price": t1, "cleared_at_ist": bar_str,
                        })
                        stats["cleared_t1"] += 1
                        resolved = True
                        break

        if resolved:
            continue

        # Fallback check for options or symbols without yfinance history using latest observed price
        latest_px = _safe_float(t.get("last_observed_px"), entry)
        latest_ts = now_str
        if sym in tracker_px:
            latest_px, latest_ts = tracker_px[sym]
            t["last_observed_px"] = latest_px

        if not is_short:
            if sl > 0 and latest_px <= sl:
                t.update({"status": "SL_HIT", "sl_hit": True, "target_status": "SL_BREACHED", "exit_price": sl, "cleared_at_ist": latest_ts})
                stats["cleared_sl"] += 1
                continue
            if t2 > 0 and latest_px >= t2:
                t.update({"status": "T2_HIT", "t1_hit": True, "t2_hit": True, "target_status": "T2_TARGET_HIT", "exit_price": t2, "cleared_at_ist": latest_ts})
                stats["cleared_t2"] += 1
                continue
            if t1 > 0 and latest_px >= t1:
                t.update({"status": "T1_HIT", "t1_hit": True, "target_status": "T1_TARGET_HIT", "exit_price": t1, "cleared_at_ist": latest_ts})
                stats["cleared_t1"] += 1
                continue
        else:
            if sl > 0 and latest_px >= sl:
                t.update({"status": "SL_HIT", "sl_hit": True, "target_status": "SL_BREACHED", "exit_price": sl, "cleared_at_ist": latest_ts})
                stats["cleared_sl"] += 1
                continue
            if t2 > 0 and latest_px <= t2:
                t.update({"status": "T2_HIT", "t1_hit": True, "t2_hit": True, "target_status": "T2_TARGET_HIT", "exit_price": t2, "cleared_at_ist": latest_ts})
                stats["cleared_t2"] += 1
                continue
            if t1 > 0 and latest_px <= t1:
                t.update({"status": "T1_HIT", "t1_hit": True, "target_status": "T1_TARGET_HIT", "exit_price": t1, "cleared_at_ist": latest_ts})
                stats["cleared_t1"] += 1
                continue

        # Neither T1/T2 nor SL hit yet -> Clear out of 'PENDING' based on chosen policy
        if unhit_policy == "CARRY_FORWARD":
            t["status"] = "CARRIED_FWD"
            t["target_status"] = "CARRIED_TO_NEXT_SESSION"
            stats["carried_fwd"] += 1
        else:
            close_px = latest_px if latest_px > 0 else entry
            t["status"] = "EOD_CLOSED"
            t["target_status"] = "EOD_UNHIT_CLOSED"
            t["exit_price"] = close_px
            t["cleared_at_ist"] = latest_ts
            stats["eod_closed"] += 1

    return trades, stats


def _fetch_safe_live_prices(
    trades: list[dict[str, Any]],
    tracker_df: pd.DataFrame,
) -> dict[str, float]:
    """Fetches live NSE prices via yfinance while blocking Nifty Spot prices from overwriting option premiums."""
    px_map: dict[str, float] = {}

    if tracker_df is not None and not tracker_df.empty:
        for _, r in tracker_df.iterrows():
            sym = str(r.get("symbol") or r.get("Symbol") or "").strip().upper()
            px = _safe_float(r.get("last_observed_px") or r.get("ltp") or r.get("entry"), 0.0)
            if sym and px > 0:
                if _is_option_symbol(sym) and px > 5000:
                    continue
                px_map[sym] = px

    equity_syms = sorted({
        str(t.get("symbol", "")).strip().upper()
        for t in trades
        if t.get("symbol")
        and not _is_option_symbol(str(t.get("symbol", "")))
        and str(t.get("status", "")).upper() in ("OPEN", "AUTO_TRACKED", "CARRIED_FWD")
    })

    if equity_syms:
        try:
            yf_tickers = [s if (s.endswith(".NS") or s.endswith(".BO") or s.startswith("^")) else f"{s}.NS" for s in equity_syms]
            data = yf.download(yf_tickers, period="1d", interval="5m", progress=False, threads=True)
            if not data.empty and "Close" in data:
                close_df = data["Close"]
                if isinstance(close_df, pd.Series):
                    s_clean = close_df.dropna()
                    if not s_clean.empty:
                        px_map[equity_syms[0]] = round(float(s_clean.iloc[-1]), 2)
                else:
                    for raw_sym, yf_sym in zip(equity_syms, yf_tickers):
                        if yf_sym in close_df.columns:
                            s_clean = close_df[yf_sym].dropna()
                            if not s_clean.empty:
                                px_map[raw_sym] = round(float(s_clean.iloc[-1]), 2)
        except Exception:
            pass

    return px_map


def _promote_all_sources_to_ledger(
    trades: list[dict[str, Any]],
    tracker_df: pd.DataFrame,
    default_lots: int = 1,
    only_market_hours: bool = True,
) -> tuple[list[dict[str, Any]], int]:
    """Unifies picks from pick_click_ledger.csv, market_tracker_log.csv, and session_state into permanent ledger."""
    candidates: list[dict[str, Any]] = []
    qty_default = max(int(default_lots), 1) * LOT_SIZE

    pick_df = load_pick_click_ledger()
    if pick_df is not None and not pick_df.empty:
        for _, row in pick_df.iterrows():
            sym = str(row.get("symbol") or "").strip().upper()
            if not _is_valid_symbol(sym):
                continue
            ts_raw = str(row.get("logged_at_ist") or "").replace(" IST", "").strip()
            if not ts_raw or (only_market_hours and not _is_valid_market_ts(ts_raw)):
                continue
            entry = _safe_float(row.get("entry_price"), 0.0)
            if entry <= 0:
                continue
            pg = canonical_page_name(str(row.get("module") or "Scanner_Module"))
            date_tag, time_tag = _extract_dt_tokens(ts_raw)
            side = str(row.get("side") or "BUY").upper()
            is_short = "SELL" in side or "SHORT" in side
            sl = _safe_float(row.get("stop_loss"), 0.0) or round(entry * (1.02 if is_short else 0.98), 2)
            t1 = _safe_float(row.get("target_1"), 0.0) or round(entry * (0.97 if is_short else 1.03), 2)
            t2 = _safe_float(row.get("target_2"), 0.0) or round(entry * (0.94 if is_short else 1.06), 2)

            candidates.append({
                "trade_id": f"PKL_{date_tag}_{time_tag}_{pg}_{sym}",
                "recorded_at_ist": ts_raw,
                "bucket_ist": ts_raw[:16],
                "source_page": pg,
                "symbol": sym,
                "side": "SELL" if is_short else "BUY",
                "qty": qty_default,
                "entry": entry,
                "sl": sl,
                "t1": t1,
                "t2": t2,
                "last_observed_px": entry,
                "max_seen_px": entry,
                "min_seen_px": entry,
                "t1_hit": False,
                "t2_hit": False,
                "sl_hit": False,
                "target_status": "PENDING_TARGET",
                "status": "AUTO_TRACKED",
                "exit_price": None,
                "cleared_at_ist": None,
                "notes": str(row.get("notes") or f"Auto-captured from {pg}"),
            })

    if tracker_df is not None and not tracker_df.empty:
        for _, row in tracker_df.iterrows():
            sym = str(
                row.get("symbol") or row.get("ticker") or row.get("stock") or row.get("Symbol") or ""
            ).strip().upper()
            if not _is_valid_symbol(sym):
                continue
            ts_raw = str(
                row.get("recorded_at_ist") or row.get("bucket_ist") or row.get("timestamp") or ""
            ).strip()
            if not ts_raw or (only_market_hours and not _is_valid_market_ts(ts_raw)):
                continue
            pg = canonical_page_name(
                str(row.get("source_page") or row.get("page") or row.get("Page") or "Scanner_Page")
            )
            date_tag, time_tag = _extract_dt_tokens(ts_raw)
            entry = _safe_float(row.get("entry") or row.get("price") or row.get("ltp"), 0.0)
            if entry <= 0:
                continue
            side = str(row.get("side") or row.get("signal") or row.get("action") or "BUY").upper()
            is_short = "SELL" in side or "SHORT" in side
            sl = _safe_float(row.get("sl") or row.get("stop_loss"), 0.0) or round(entry * (1.02 if is_short else 0.98), 2)
            t1 = _safe_float(row.get("t1") or row.get("target_1") or row.get("target"), 0.0) or round(entry * (0.97 if is_short else 1.03), 2)
            t2 = _safe_float(row.get("t2") or row.get("target_2"), 0.0) or round(entry * (0.94 if is_short else 1.06), 2)

            raw_tid = str(row.get("trade_id") or "").strip()
            if raw_tid and time_tag in raw_tid:
                tid = raw_tid
            elif raw_tid:
                tid = f"{raw_tid}_{time_tag}"
            else:
                tid = f"TRK_{date_tag}_{time_tag}_{pg}_{sym}"

            candidates.append({
                "trade_id": tid,
                "recorded_at_ist": ts_raw,
                "bucket_ist": ts_raw[:16],
                "source_page": pg,
                "symbol": sym,
                "side": "SELL" if is_short else "BUY",
                "qty": _safe_int(row.get("qty"), qty_default),
                "entry": entry,
                "sl": sl,
                "t1": t1,
                "t2": t2,
                "last_observed_px": entry,
                "max_seen_px": entry,
                "min_seen_px": entry,
                "t1_hit": False,
                "t2_hit": False,
                "sl_hit": False,
                "target_status": "PENDING_TARGET",
                "status": "AUTO_TRACKED",
                "exit_price": None,
                "cleared_at_ist": None,
                "notes": str(row.get("notes") or row.get("reason") or f"Auto-captured from {pg}"),
            })

    live_picks = st.session_state.get("live_scanner_picks", {})
    if isinstance(live_picks, dict):
        for page_key, items in live_picks.items():
            if not isinstance(items, list):
                continue
            pg = canonical_page_name(str(page_key))
            for item in items:
                if not isinstance(item, dict):
                    continue
                sym = str(item.get("symbol") or item.get("ticker") or "").strip().upper()
                if not _is_valid_symbol(sym):
                    continue
                ts_raw = str(item.get("recorded_at_ist") or "").strip()
                if not ts_raw or (only_market_hours and not _is_valid_market_ts(ts_raw)):
                    continue
                entry = _safe_float(item.get("entry") or item.get("ltp") or item.get("price"), 0.0)
                if entry <= 0:
                    continue
                date_tag, time_tag = _extract_dt_tokens(ts_raw)
                side = str(item.get("side") or "BUY").upper()
                is_short = "SELL" in side or "SHORT" in side
                sl = _safe_float(item.get("sl"), round(entry * (1.02 if is_short else 0.98), 2))
                t1 = _safe_float(item.get("t1"), round(entry * (0.97 if is_short else 1.03), 2))
                t2 = _safe_float(item.get("t2"), round(entry * (0.94 if is_short else 1.06), 2))

                raw_tid = str(item.get("trade_id") or "").strip()
                if raw_tid and time_tag in raw_tid:
                    tid = raw_tid
                elif raw_tid:
                    tid = f"{raw_tid}_{time_tag}"
                else:
                    tid = f"LIVE_{date_tag}_{time_tag}_{pg}_{sym}"

                candidates.append({
                    "trade_id": tid,
                    "recorded_at_ist": ts_raw,
                    "bucket_ist": ts_raw[:16],
                    "source_page": pg,
                    "symbol": sym,
                    "side": "SELL" if is_short else "BUY",
                    "qty": _safe_int(item.get("qty"), qty_default),
                    "entry": entry,
                    "sl": sl,
                    "t1": t1,
                    "t2": t2,
                    "last_observed_px": entry,
                    "max_seen_px": entry,
                    "min_seen_px": entry,
                    "t1_hit": False,
                    "t2_hit": False,
                    "sl_hit": False,
                    "target_status": "PENDING_TARGET",
                    "status": "AUTO_TRACKED",
                    "exit_price": None,
                    "cleared_at_ist": None,
                    "notes": str(item.get("notes") or f"Live setup from {pg}"),
                })

    if not candidates:
        return trades, 0

    before_len = len(trades)
    merged = _merge_trades_by_id(trades, candidates)
    added_count = max(len(merged) - before_len, 0)
    return merged, added_count


def _compute_trade_pnl_rs(trade: dict[str, Any]) -> float:
    status = str(trade.get("status", "OPEN")).upper()
    qty = max(_safe_int(trade.get("qty"), LOT_SIZE), 1)
    entry = _safe_float(trade.get("entry"), 0.0)
    sl = _safe_float(trade.get("sl"), entry * 0.98)
    t1 = _safe_float(trade.get("t1"), entry * 1.03)
    t2 = _safe_float(trade.get("t2"), entry * 1.06)
    side = str(trade.get("side", "BUY")).upper()
    is_short = "SELL" in side or "SHORT" in side
    exit_px = trade.get("exit_price")

    if status in ("OPEN", "AUTO_TRACKED", "CARRIED_FWD", "SKIPPED"):
        return 0.0

    px_used = _safe_float(exit_px, 0.0)
    if px_used <= 0:
        if status == "SL_HIT":
            px_used = sl
        elif status == "T1_HIT":
            px_used = t1
        elif status == "T2_HIT":
            px_used = t2
        elif status in ("TIME_EXIT", "EOD_CLOSED"):
            px_used = _safe_float(trade.get("last_observed_px"), entry)

    if px_used <= 0:
        return 0.0
    diff = (entry - px_used) if is_short else (px_used - entry)
    return round(diff * qty, 2)


def _compute_projected_t1_pnl_rs(trade: dict[str, Any]) -> float:
    status = str(trade.get("status", "OPEN")).upper()
    if status in CLOSED_STATUSES:
        return _compute_trade_pnl_rs(trade)
    if status == "SKIPPED":
        return 0.0
    qty = max(_safe_int(trade.get("qty"), LOT_SIZE), 1)
    entry = _safe_float(trade.get("entry"), 0.0)
    t1 = _safe_float(trade.get("t1"), 0.0)
    side = str(trade.get("side", "BUY")).upper()
    is_short = "SELL" in side or "SHORT" in side
    if entry > 0 and t1 > 0:
        diff = (entry - t1) if is_short else (t1 - entry)
        return round(diff * qty, 2)
    return 0.0


def _compute_projected_t2_pnl_rs(trade: dict[str, Any]) -> float:
    status = str(trade.get("status", "OPEN")).upper()
    if status in CLOSED_STATUSES:
        return _compute_trade_pnl_rs(trade)
    if status == "SKIPPED":
        return 0.0
    qty = max(_safe_int(trade.get("qty"), LOT_SIZE), 1)
    entry = _safe_float(trade.get("entry"), 0.0)
    t2 = _safe_float(trade.get("t2"), 0.0)
    side = str(trade.get("side", "BUY")).upper()
    is_short = "SELL" in side or "SHORT" in side
    if entry > 0 and t2 > 0:
        diff = (entry - t2) if is_short else (t2 - entry)
        return round(diff * qty, 2)
    return 0.0


def _compute_target_running_label(
    entry: float,
    sl: float,
    t1: float,
    t2: float,
    latest: float,
    side: str,
    t1_hit: bool,
    t2_hit: bool,
    sl_hit: bool,
) -> str:
    """Returns a human-readable progress string showing where price is running vs SL/T1/T2."""
    if t2_hit:
        return "🎯 T2 Hit (100%)"
    if sl_hit:
        return "🛑 SL Hit"

    is_short = "SELL" in side.upper() or "SHORT" in side.upper()
    if t1_hit:
        if t2 > 0 and t1 > 0 and t2 != t1:
            span = (t1 - t2) if is_short else (t2 - t1)
            prog = (t1 - latest) if is_short else (latest - t1)
            if span > 0:
                pct_t2 = max(0.0, min(100.0, (prog / span) * 100.0))
                return f"✅ T1 Hit → {pct_t2:.0f}% to T2"
        return "✅ T1 Hit"

    if entry <= 0 or latest <= 0:
        return "⚪ N/A"

    if not is_short:
        if latest >= entry and t1 > entry:
            pct = min(100.0, ((latest - entry) / (t1 - entry)) * 100.0)
            return f"🟢 {pct:.0f}% to T1 (₹{max(0.0, t1 - latest):.2f} left)"
        if latest < entry and sl > 0 and entry > sl:
            pct_sl = min(100.0, ((entry - latest) / (entry - sl)) * 100.0)
            return f"🟠 {pct_sl:.0f}% to SL (₹{max(0.0, latest - sl):.2f} buf)"
        return "⚪ At Entry"

    if latest <= entry and t1 > 0 and entry > t1:
        pct = min(100.0, ((entry - latest) / (entry - t1)) * 100.0)
        return f"🟢 {pct:.0f}% to T1 (₹{max(0.0, latest - t1):.2f} left)"
    if latest > entry and sl > entry:
        pct_sl = min(100.0, ((latest - entry) / (sl - entry)) * 100.0)
        return f"🟠 {pct_sl:.0f}% to SL (₹{max(0.0, sl - latest):.2f} buf)"
    return "⚪ At Entry"


def _build_ledger_df(trades: list[dict[str, Any]]) -> pd.DataFrame:
    if not trades:
        return pd.DataFrame()
    rows: list[dict[str, Any]] = []
    for idx, t in enumerate(trades):
        dt_ist = _parse_trade_ist_dt(t)
        pnl_rs = _compute_trade_pnl_rs(t)
        proj_t1_rs = _compute_projected_t1_pnl_rs(t)
        proj_t2_rs = _compute_projected_t2_pnl_rs(t)
        status_u = str(t.get("status", "OPEN")).upper()
        is_closed = status_u in CLOSED_STATUSES
        t1_hit = bool(t.get("t1_hit", False)) or status_u in ("T1_HIT", "T2_HIT")
        t2_hit = bool(t.get("t2_hit", False)) or status_u == "T2_HIT"
        sl_hit = bool(t.get("sl_hit", False)) or status_u == "SL_HIT"

        if pd.notna(dt_ist):
            iso_cal = dt_ist.isocalendar()
            date_str = dt_ist.strftime("%Y-%m-%d")
            time_only = dt_ist.strftime("%H:%M:%S")
            week_str = f"{iso_cal.year}-W{int(iso_cal.week):02d}"
            month_str = dt_ist.strftime("%Y-%m")
            year_str = dt_ist.strftime("%Y")
            ts_str = dt_ist.strftime("%Y-%m-%d %H:%M:%S")
            in_mkt_hrs = _is_market_open_ist(dt_ist)
        else:
            date_str = str(t.get("Date") or "Unknown")
            time_only = str(t.get("Time") or "")
            week_str = str(t.get("Week") or "Unknown")
            month_str = str(t.get("Month") or "Unknown")
            year_str = str(t.get("Year") or "Unknown")
            ts_str = str(t.get("recorded_at_ist", ""))
            in_mkt_hrs = False

        clear_dt = _parse_ist_str(t.get("cleared_at_ist"))
        if pd.isna(clear_dt) and is_closed:
            clear_dt = dt_ist

        clear_ts_str = clear_dt.strftime("%Y-%m-%d %H:%M:%S") if pd.notna(clear_dt) else ("Active (Carried)" if status_u == "CARRIED_FWD" else "Open")
        clear_date_str = clear_dt.strftime("%Y-%m-%d") if pd.notna(clear_dt) else ("CARRIED_FWD" if status_u == "CARRIED_FWD" else "OPEN")
        hold_label, hold_days = _compute_hold_span(dt_ist, clear_dt)
        if status_u == "CARRIED_FWD":
            hold_label = "Carried Forward (Active)"

        if t2_hit:
            outcome_label = "T2_HIT"
        elif t1_hit:
            outcome_label = "T1_HIT"
        elif sl_hit:
            outcome_label = "SL_HIT"
        elif status_u == "EOD_CLOSED":
            outcome_label = "EOD_CLOSED (Unhit)"
        elif status_u == "CARRIED_FWD":
            outcome_label = "CARRIED_FWD"
        else:
            outcome_label = "PENDING"

        entry_val = _safe_float(t.get("entry"), 0.0)
        sl_val = _safe_float(t.get("sl"), 0.0)
        t1_val = _safe_float(t.get("t1"), 0.0)
        t2_val = _safe_float(t.get("t2"), 0.0)
        side_val = str(t.get("side", "BUY"))
        latest_val = _safe_float(t.get("last_observed_px") or t.get("exit_price") or entry_val, entry_val)
        target_running = _compute_target_running_label(
            entry=entry_val,
            sl=sl_val,
            t1=t1_val,
            t2=t2_val,
            latest=latest_val,
            side=side_val,
            t1_hit=t1_hit,
            t2_hit=t2_hit,
            sl_hit=sl_hit,
        )

        rows.append({
            "#": idx,
            "trade_id": str(t.get("trade_id", "")),
            "Time (IST)": ts_str,
            "Time Only": time_only,
            "Session": "Market Hours" if in_mkt_hrs else "After-Hours",
            "In_Mkt_Hrs": in_mkt_hrs,
            "Date": date_str,
            "Cleared At (IST)": clear_ts_str,
            "Cleared Date": clear_date_str,
            "Hold Duration": hold_label,
            "Hold Days": hold_days,
            "Week": week_str,
            "Month": month_str,
            "Year": year_str,
            "Page": canonical_page_name(str(t.get("source_page") or t.get("page") or "Unknown")),
            "Symbol": str(t.get("symbol", "")),
            "Side": side_val,
            "Qty": _safe_int(t.get("qty"), LOT_SIZE),
            "Entry": entry_val,
            "SL": sl_val,
            "T1": t1_val,
            "T2": t2_val,
            "Latest Px": latest_val,
            "Target Running": target_running,
            "T1_Hit": t1_hit,
            "T2_Hit": t2_hit,
            "SL_Hit": sl_hit,
            "Target Outcome": outcome_label,
            "Status": status_u,
            "Is_Closed": is_closed,
            "Is_Win": is_closed and pnl_rs > 0,
            "Is_Loss": is_closed and pnl_rs < 0,
            "Exit Px": t.get("exit_price"),
            "Realized PnL (₹)": pnl_rs,
            "Proj T1 PnL (₹)": proj_t1_rs,
            "Proj T2 PnL (₹)": proj_t2_rs,
            "Notes": str(t.get("notes", "")),
        })
    return pd.DataFrame(rows)


def _rollup_table(df: pd.DataFrame, group_col: str) -> pd.DataFrame:
    if df.empty or group_col not in df.columns:
        return pd.DataFrame()
    out_rows: list[dict[str, Any]] = []
    for key, grp in df.groupby(group_col, dropna=False):
        n = len(grp)
        t1_cnt = int(grp["T1_Hit"].sum())
        t2_cnt = int(grp["T2_Hit"].sum())
        sl_cnt = int(grp["SL_Hit"].sum())
        eod_cnt = int((grp["Status"] == "EOD_CLOSED").sum())
        open_cnt = int((~grp["Is_Closed"]).sum())
        closed_grp = grp[grp["Is_Closed"]]
        realized = round(float(closed_grp["Realized PnL (₹)"].sum()), 2) if not closed_grp.empty else 0.0
        proj_t1 = round(float(grp["Proj T1 PnL (₹)"].sum()), 2)
        proj_t2 = round(float(grp["Proj T2 PnL (₹)"].sum()), 2)
        wins_cnt = int(closed_grp["Is_Win"].sum()) if not closed_grp.empty else 0
        losses_cnt = int(closed_grp["Is_Loss"].sum()) if not closed_grp.empty else 0
        out_rows.append({
            group_col: str(key),
            "Triggered": n,
            "T1 Accuracy": f"{t1_cnt}/{n} ({round((t1_cnt / n) * 100, 1) if n else 0.0}%)",
            "T2 Accuracy": f"{t2_cnt}/{n} ({round((t2_cnt / n) * 100, 1) if n else 0.0}%)",
            "SL Hit": f"{sl_cnt}/{n} ({round((sl_cnt / n) * 100, 1) if n else 0.0}%)",
            "EOD Unhit": eod_cnt,
            "Open/Carried": open_cnt,
            "W / L": f"{wins_cnt}W / {losses_cnt}L",
            "Realized PnL (₹)": realized,
            "Proj T1 (₹)": proj_t1,
            "Proj T2 (₹)": proj_t2,
        })
    res = pd.DataFrame(out_rows)
    return res.sort_values(group_col, ascending=False).reset_index(drop=True)


def _build_excel_bytes(ledger_df: pd.DataFrame, tracker_df: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        if ledger_df.empty:
            pd.DataFrame(columns=[
                "Date (IST)", "Time (IST)", "Cleared At (IST)", "Hold Duration", "Session", "Week", "Month",
                "Source Page", "Symbol", "Side", "Qty", "Entry (₹)", "Stop-Loss (₹)", "Target 1 (₹)", "Target 2 (₹)",
                "Latest / Exit Px", "Target Running", "Target Outcome", "Status", "T1 Hit?", "T2 Hit?", "SL Hit?",
                "Realized PnL (₹)", "Proj T1 PnL (₹)", "Proj T2 PnL (₹)", "Notes"
            ]).to_excel(writer, sheet_name="Master_Ledger", index=False)
        else:
            export_df = pd.DataFrame({
                "Date (IST)": ledger_df["Date"],
                "Time (IST)": ledger_df["Time Only"],
                "Cleared At (IST)": ledger_df["Cleared At (IST)"],
                "Hold Duration": ledger_df["Hold Duration"],
                "Session": ledger_df["Session"],
                "Week": ledger_df["Week"],
                "Month": ledger_df["Month"],
                "Source Page": ledger_df["Page"],
                "Symbol": ledger_df["Symbol"],
                "Side": ledger_df["Side"],
                "Qty": ledger_df["Qty"],
                "Entry (₹)": ledger_df["Entry"],
                "Stop-Loss (₹)": ledger_df["SL"],
                "Target 1 (₹)": ledger_df["T1"],
                "Target 2 (₹)": ledger_df["T2"],
                "Latest / Exit Px": ledger_df["Latest Px"],
                "Target Running": ledger_df["Target Running"],
                "Target Outcome": ledger_df["Target Outcome"],
                "Status": ledger_df["Status"],
                "T1 Hit?": ledger_df["T1_Hit"].astype(int),
                "T2 Hit?": ledger_df["T2_Hit"].astype(int),
                "SL Hit?": ledger_df["SL_Hit"].astype(int),
                "Realized PnL (₹)": ledger_df["Realized PnL (₹)"],
                "Proj T1 PnL (₹)": ledger_df["Proj T1 PnL (₹)"],
                "Proj T2 PnL (₹)": ledger_df["Proj T2 PnL (₹)"],
                "Notes": ledger_df["Notes"],
            })
            export_df.to_excel(writer, sheet_name="Master_Ledger", index=False)
            _rollup_table(ledger_df, "Page").to_excel(writer, sheet_name="Page_Accuracy_Summary", index=False)
            _rollup_table(ledger_df, "Date").to_excel(writer, sheet_name="Daily_Rollup", index=False)
            _rollup_table(ledger_df, "Hold Duration").to_excel(writer, sheet_name="Intraday_vs_CarryFwd", index=False)
            _rollup_table(ledger_df, "Month").to_excel(writer, sheet_name="Monthly_Rollup", index=False)

        if not tracker_df.empty:
            tracker_df.to_excel(writer, sheet_name="Raw_Tracker_Log", index=False)

    return buf.getvalue()


def _import_uploaded_file(uploaded_file: Any) -> list[dict[str, Any]]:
    name = str(uploaded_file.name).lower()
    if name.endswith(".json"):
        raw = json.loads(uploaded_file.read().decode("utf-8"))
        return raw if isinstance(raw, list) else []

    if name.endswith(".xlsx"):
        df = pd.read_excel(uploaded_file, sheet_name="Master_Ledger")
    else:
        df = pd.read_csv(uploaded_file)

    imported: list[dict[str, Any]] = []
    for idx, r in df.iterrows():
        sym = str(r.get("Symbol") or r.get("symbol") or "").strip()
        if not sym:
            continue
        date_s = str(r.get("Date (IST)") or r.get("Date") or _now_ist().strftime("%Y-%m-%d")).strip()
        time_s = str(r.get("Time (IST)") or r.get("Time Only") or "09:15:00").strip()
        ts_full = f"{date_s} {time_s}" if len(time_s) <= 8 else time_s
        date_tag, time_tag = _extract_dt_tokens(ts_full)
        pg = canonical_page_name(str(r.get("Source Page") or r.get("Page") or "Imported_Excel"))
        entry = _safe_float(r.get("Entry (₹)") or r.get("Entry") or r.get("entry"), 0.0)
        sl = _safe_float(r.get("Stop-Loss (₹)") or r.get("SL") or r.get("sl"), 0.0)
        t1 = _safe_float(r.get("Target 1 (₹)") or r.get("T1") or r.get("t1"), 0.0)
        t2 = _safe_float(r.get("Target 2 (₹)") or r.get("T2") or r.get("t2"), 0.0)
        latest_px = _safe_float(r.get("Latest / Exit Px") or r.get("Latest Px"), entry)
        status = str(r.get("Status") or "AUTO_TRACKED").upper()
        cleared_at = str(r.get("Cleared At (IST)") or "").strip()
        imported.append({
            "trade_id": f"IMP_{date_tag}_{time_tag}_{pg}_{sym}_{idx}",
            "recorded_at_ist": ts_full,
            "bucket_ist": ts_full[:16],
            "source_page": pg,
            "symbol": sym,
            "side": str(r.get("Side") or "BUY").upper(),
            "qty": _safe_int(r.get("Qty"), LOT_SIZE),
            "entry": entry,
            "sl": sl,
            "t1": t1,
            "t2": t2,
            "last_observed_px": latest_px,
            "max_seen_px": max(entry, latest_px),
            "min_seen_px": min(entry, latest_px) if latest_px > 0 else entry,
            "t1_hit": status in ("T1_HIT", "T2_HIT"),
            "t2_hit": status == "T2_HIT",
            "sl_hit": status == "SL_HIT",
            "target_status": "T2_TARGET_HIT" if status == "T2_HIT" else ("T1_TARGET_HIT" if status == "T1_HIT" else ("SL_BREACHED" if status == "SL_HIT" else "PENDING_TARGET")),
            "status": status,
            "exit_price": latest_px if status in CLOSED_STATUSES else None,
            "cleared_at_ist": cleared_at if cleared_at not in ("", "Open", "Active (Carried)") else None,
            "notes": str(r.get("Notes") or "Restored from Excel/CSV"),
        })
    return imported


# ---------------------------------------------------------
# HEADER & TOP CONTROLS
# ---------------------------------------------------------
now_ist = _now_ist()
today_ist_str = now_ist.strftime("%Y-%m-%d")
market_open = _is_market_open_ist(now_ist)
gh_token_present, gh_repo, gh_branch, _ = _gh_config()

h1, h2 = st.columns([2.3, 2.1])
with h1:
    st.title("📒 Permanent Cross-Check Ledger & Target Accuracy")
    st.markdown(
        "Automatically captures **market-hours setups (9:15 AM – 3:30 PM IST)** across all pages, replays candles to see **when T1 / T2 / SL cleared** (Intraday vs. Next-Day/Weekly), "
        "and lets you **close or carry forward pending rows in one click**."
    )

with h2:
    st.markdown("<br>", unsafe_allow_html=True)
    b1, b2, b3, b4, b5 = st.columns([1.2, 1.3, 0.85, 0.85, 0.9])
    pull_gh_clicked = False
    manual_sync_clicked = False
    reconcile_clicked = False
    with b1:
        if st.button("🔄 Auto-Fetch & Sync", type="primary", use_container_width=True):
            manual_sync_clicked = True
            st.cache_data.clear()
    with b2:
        if st.button("⚡ Reconcile Pending", use_container_width=True, help="Replays historical candles to check if T1/T2/SL hit intraday or over subsequent days, and clears all PENDING statuses."):
            reconcile_clicked = True
            st.cache_data.clear()
    with b3:
        if st.button("☁️ Pull GH", use_container_width=True):
            pull_gh_clicked = True
    with b4:
        sync_gh_toggle = st.toggle(
            "GH Sync",
            value=bool(st.session_state.get("auto_sync_github_ledger", bool(gh_token_present))),
        )
        st.session_state["auto_sync_github_ledger"] = sync_gh_toggle
    with b5:
        auto_5m_refresh = st.toggle(
            "Auto (5m)",
            value=bool(st.session_state.get("ledger_auto_5m_refresh", True)),
            help="Automatically checks live prices & T1/T2/SL every 5 minutes during market hours (9:15 AM - 3:30 PM IST).",
        )
        st.session_state["ledger_auto_5m_refresh"] = auto_5m_refresh

    status_badge = "🟢 Market Open (Recording Active)" if market_open else "🟡 Market Closed (Auto-Record Paused)"
    gh_badge = f"☁️ GH Save: ON ({gh_repo})" if gh_token_present else "⚠️ GH Token Missing"
    timer_badge = "⏱️ 5m Timer ON" if (auto_5m_refresh and market_open) else "⏸️ Timer Idle"
    st.caption(f"{status_badge} • **{now_ist.strftime('%I:%M:%S %p IST')}** • {gh_badge} • {timer_badge}")

# Hands-free 5-minute browser auto-refresh ONLY while market is open
if auto_5m_refresh and market_open:
    components.html(
        """
        <script>
        setTimeout(function() {
            window.parent.document.querySelectorAll('button').forEach(function(btn) {
                if (btn.innerText && btn.innerText.includes('Auto-Fetch & Sync')) {
                    btn.click();
                }
            });
        }, 300000);
        </script>
        """,
        height=0,
    )

st.markdown("---")

# ---------------------------------------------------------
# 1. READ ACTIVE TRACKING SETTINGS (EDITED IN SETTINGS TAB)
# ---------------------------------------------------------
default_lots = int(st.session_state.get("ledger_default_lots", 1))
unhit_mode = str(st.session_state.get("ledger_unhit_mode", "Close at EOD / Latest Px"))
auto_all_pages = bool(st.session_state.get("auto_record_all_pages", True))
only_mkt_hours = bool(st.session_state.get("only_market_hours_ledger", True))
auto_promote = bool(st.session_state.get("auto_promote_to_ledger", True))
auto_fetch_px = bool(st.session_state.get("auto_fetch_prices_in_ledger", True))
auto_close_targets = bool(st.session_state.get("auto_close_on_target_or_sl", True))

# Load existing permanent ledger (auto-pull from GitHub on fresh session if token is configured)
first_load_pull = bool(gh_token_present) and not st.session_state.get("_ledger_initial_gh_pulled", False)
trades = _load_ledger_trades(pull_remote=(pull_gh_clicked or first_load_pull))
if pull_gh_clicked or first_load_pull:
    gh_list = _fetch_ledger_from_github()
    if isinstance(gh_list, list) and gh_list:
        trades = _merge_trades_by_id(trades, gh_list)
    st.session_state["_ledger_initial_gh_pulled"] = True

tracker_df = _load_tracker_df()

# BRIDGE: Promote setups (strictly filtered to market hours when enabled)
promoted_count = 0
if auto_promote and (market_open or manual_sync_clicked or pull_gh_clicked or reconcile_clicked):
    trades, promoted_count = _promote_all_sources_to_ledger(
        trades=trades,
        tracker_df=tracker_df,
        default_lots=default_lots,
        only_market_hours=only_mkt_hours,
    )

# Handle 1-click Reconcile & Close Pending
reconcile_summary = None
if reconcile_clicked and trades:
    policy_code = "CARRY_FORWARD" if "Carry" in unhit_mode else "CLOSE_AT_EOD"
    trades, reconcile_summary = _reconcile_pending_trades(
        trades=trades,
        tracker_df=tracker_df,
        unhit_policy=policy_code,
    )
    _save_ledger_trades(trades, f"Reconcile pending trades ({policy_code})")

fetched_px_map = _fetch_safe_live_prices(trades, tracker_df) if (auto_fetch_px and trades and (market_open or manual_sync_clicked)) else {}

trades, eval_changed = evaluate_target_progress(
    trades=trades,
    tracker_df=tracker_df,
    auto_close_on_target_or_sl=auto_close_targets,
    fetched_prices=fetched_px_map,
)
if eval_changed or pull_gh_clicked or promoted_count > 0:
    _save_ledger_trades(trades, f"Sync {promoted_count} new market-hours setups & evaluate T1/T2/SL")

if reconcile_summary is not None:
    st.success(
        f"✅ Reconciled Pending Rows: **{reconcile_summary['cleared_t2']} T2 Hits**, "
        f"**{reconcile_summary['cleared_t1']} T1 Hits**, **{reconcile_summary['cleared_sl']} SL Hits**, "
        f"**{reconcile_summary['eod_closed']} Closed at EOD/Latest Px**, "
        f"**{reconcile_summary['carried_fwd']} Carried Forward**."
    )

ledger_df = _build_ledger_df(trades)

# ---------------------------------------------------------
# 2. PROJECTED vs TARGET 1 / TARGET 2 / SL ACCURACY SUMMARY
# ---------------------------------------------------------
total_projected = len(ledger_df)
t1_hits = int(ledger_df["T1_Hit"].sum()) if not ledger_df.empty else 0
t2_hits = int(ledger_df["T2_Hit"].sum()) if not ledger_df.empty else 0
sl_hits = int(ledger_df["SL_Hit"].sum()) if not ledger_df.empty else 0
eod_closed_cnt = int((ledger_df["Status"] == "EOD_CLOSED").sum()) if not ledger_df.empty else 0
pending_cnt = int((~ledger_df["Is_Closed"]).sum()) if not ledger_df.empty else 0

t1_rate = round((t1_hits / total_projected) * 100.0, 1) if total_projected else 0.0
t2_rate = round((t2_hits / total_projected) * 100.0, 1) if total_projected else 0.0
sl_rate = round((sl_hits / total_projected) * 100.0, 1) if total_projected else 0.0

closed_df = ledger_df[ledger_df["Is_Closed"]] if not ledger_df.empty else pd.DataFrame()
realized_total = round(float(closed_df["Realized PnL (₹)"].sum()), 2) if not closed_df.empty else 0.0
proj_t1_total = round(float(ledger_df["Proj T1 PnL (₹)"].sum()), 2) if not ledger_df.empty else 0.0
proj_t2_total = round(float(ledger_df["Proj T2 PnL (₹)"].sum()), 2) if not ledger_df.empty else 0.0

m1, m2, m3, m4, m5, m6 = st.columns(6)
m1.metric("Triggered Setups", f"{total_projected}", f"Open/Carried: {pending_cnt}")
m2.metric("Target 1 (T1) Hits", f"{t1_hits} ({t1_rate:.1f}%)", f"Proj T1: ₹{proj_t1_total:+,.0f}")
m3.metric("Target 2 (T2) Hits", f"{t2_hits} ({t2_rate:.1f}%)", f"Proj T2: ₹{proj_t2_total:+,.0f}")
m4.metric("Stop-Loss (SL) Hits", f"{sl_hits} ({sl_rate:.1f}%)", f"EOD Unhit: {eod_closed_cnt}")
m5.metric("Realized PnL (₹)", f"₹{realized_total:+,.0f}", f"Closed: {len(closed_df)}")
m6.metric("Tracker Log Rows", f"{len(tracker_df)}", f"Auto-Fetched: {len(fetched_px_map)} px")

tab_ledger, tab_score, tab_manage, tab_settings = st.tabs([
    "📋 Live Ledger & Review",
    "🏆 Page Scorecard & Rollups",
    "➕ Add / Cleanup / Excel",
    "⚙️ Settings & Raw Feed",
])

# ---------------------------------------------------------
# 3. BY-PAGE ACCURACY & PROFIT SCORECARD (WITH FILTER DROPDOWNS)
# ---------------------------------------------------------
with tab_score:
    st.markdown("### 🧭 Page-by-Page Accuracy Scorecard (Triggered Stocks vs Target Reached)")
    if ledger_df.empty:
        st.info("No triggered setups in the ledger yet. Open any scanner page during market hours to auto-capture its signals, or upload a past Excel file.")
    else:
        sc_df = _rollup_table(ledger_df, "Page")
        sc_f1, sc_f2, sc_f3 = st.columns([2.2, 1.1, 1.1])
        with sc_f1:
            sc_pages = st.multiselect(
                "Filter Scorecard by Page",
                options=sorted(sc_df["Page"].unique().tolist()),
                default=[],
                placeholder="All Pages (select to filter)...",
                key="sc_filter_pages",
            )
        with sc_f2:
            sc_min_trig = st.number_input("Min Triggered Setups", min_value=1, max_value=500, value=1, step=1, key="sc_min_trig")
        with sc_f3:
            st.markdown("<br>", unsafe_allow_html=True)
            sc_only_realized = st.checkbox("Only pages with Realized PnL ≠ 0", value=False, key="sc_only_realized")

        filtered_sc = sc_df.copy()
        if sc_pages:
            filtered_sc = filtered_sc[filtered_sc["Page"].isin(sc_pages)]
        if sc_min_trig > 1:
            filtered_sc = filtered_sc[filtered_sc["Triggered"] >= sc_min_trig]
        if sc_only_realized:
            filtered_sc = filtered_sc[filtered_sc["Realized PnL (₹)"] != 0]

        st.dataframe(filtered_sc, use_container_width=True, hide_index=True)

# ---------------------------------------------------------
# 4. MASTER CROSS-CHECK LEDGER & EASY CLEANUP CONTROLS
# ---------------------------------------------------------
with tab_manage:
    st.markdown("### 📥 Excel Backup / Restore")
    xl1, xl2 = st.columns([1.4, 2.0])
    with xl1:
        st.download_button(
            "⬇️ Download Daily Excel Ledger (.xlsx)",
            data=_build_excel_bytes(ledger_df, tracker_df),
            file_name=f"Trading_Ledger_AllPages_{today_ist_str}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            type="primary",
            use_container_width=True,
        )
    with xl2:
        with st.expander("⬆️ Upload Past Excel (.xlsx) / CSV / JSON to Merge into Dashboard", expanded=False):
            up_file = st.file_uploader("Select previously downloaded ledger file", type=["xlsx", "csv", "json"], key="up_ledger")
            if up_file is not None and st.button("Merge Uploaded File into Dashboard"):
                restored = _import_uploaded_file(up_file)
                if restored:
                    trades = _merge_trades_by_id(trades, restored)
                    _save_ledger_trades(trades, f"Restore {len(restored)} rows from {up_file.name}")
                    st.success(f"Merged {len(restored)} rows from {up_file.name}.")
                    st.rerun()

    st.markdown("### ➕ Add Setup & Smart Cleanup")
    act1, act2 = st.columns([1.0, 1.2])
with act1:
    with st.expander("➕ Add Setup Manually to Ledger", expanded=False):
        a1, a2, a3 = st.columns([1.4, 1.3, 0.9])
        with a1:
            add_page = st.text_input("Source Page", value="App_And_Profit_Analyser")
        with a2:
            add_sym = st.text_input("Symbol", value="NIFTY_ATM_CE")
        with a3:
            add_lots = st.number_input("Lots", min_value=1, max_value=100, value=default_lots, step=1)

        a4, a5, a6, a7 = st.columns(4)
        with a4:
            add_entry = st.number_input("Entry (₹)", min_value=0.05, max_value=100000.0, value=120.0, step=0.5)
        with a5:
            add_sl = st.number_input("SL (₹)", min_value=0.05, max_value=100000.0, value=96.0, step=0.5)
        with a6:
            add_t1 = st.number_input("T1 (₹)", min_value=0.05, max_value=100000.0, value=156.0, step=0.5)
        with a7:
            add_t2 = st.number_input("T2 (₹)", min_value=0.05, max_value=100000.0, value=198.0, step=0.5)

        if st.button("💾 Append to Permanent Ledger", use_container_width=True):
            trades.append({
                "trade_id": f"MAN_{_now_ist().strftime('%Y%m%d_%H%M%S')}_{add_sym}",
                "recorded_at_ist": _now_ist().strftime("%Y-%m-%d %H:%M:%S"),
                "bucket_ist": _now_ist().strftime("%Y-%m-%d %H:%M"),
                "source_page": canonical_page_name(add_page.strip() or "App_And_Profit_Analyser"),
                "symbol": add_sym.strip(),
                "side": "BUY",
                "qty": int(add_lots) * LOT_SIZE,
                "entry": float(add_entry),
                "sl": float(add_sl),
                "t1": float(add_t1),
                "t2": float(add_t2),
                "last_observed_px": float(add_entry),
                "max_seen_px": float(add_entry),
                "min_seen_px": float(add_entry),
                "t1_hit": False,
                "t2_hit": False,
                "sl_hit": False,
                "target_status": "PENDING_TARGET",
                "status": "AUTO_TRACKED",
                "exit_price": None,
                "cleared_at_ist": None,
                "notes": "Manual ledger entry",
            })
            _save_ledger_trades(trades, f"Append setup {add_sym}")
            st.rerun()

with act2:
    after_hrs_count = int((~ledger_df["In_Mkt_Hrs"]).sum()) if not ledger_df.empty else 0
    with st.expander(f"🧹 Clean / Remove Unwanted Rows ({after_hrs_count} After-Hours Detected)", expanded=(after_hrs_count > 0)):
        st.caption(
            "One-click cleanup for setups recorded outside NSE hours (before 9:15 AM / after 3:30 PM IST or weekends), "
            "or bulk-remove by Date / Page, or tick checkboxes in the table below."
        )
        q1, q2, q3 = st.columns(3)
        with q1:
            if st.button(
                f"🗑️ Remove After-Hours ({after_hrs_count})",
                type="primary",
                disabled=(after_hrs_count == 0 or ledger_df.empty),
                use_container_width=True,
            ):
                keep_ids = set(ledger_df[ledger_df["In_Mkt_Hrs"]]["trade_id"].tolist())
                before_n = len(trades)
                trades = [t for t in trades if str(t.get("trade_id", "")) in keep_ids]
                removed_n = before_n - len(trades)
                _save_ledger_trades(trades, f"Clean {removed_n} after-hours/weekend rows")
                st.success(f"Removed {removed_n} after-hours rows and synced to GitHub.")
                st.rerun()

        with q2:
            if st.button(
                "🧹 Deduplicate Same-5m Rows",
                disabled=ledger_df.empty,
                help="Collapses duplicate rows captured inside the same 5-min window for the same page/symbol/side, while keeping distinct time-based triggers (e.g. 10:15 vs 14:15).",
                use_container_width=True,
            ):
                deduped, removed_n = deduplicate_trades_by_bucket(trades)
                if removed_n > 0:
                    _save_ledger_trades(deduped, f"Deduplicate {removed_n} same-5m-window rows")
                    st.success(f"Collapsed {removed_n} same-5m-window duplicate(s) and synced to GitHub.")
                    st.rerun()
                else:
                    st.info("No same-5m-window duplicates found.")

        with q3:
            if st.button(
                "🗑️ Remove Unclosed Rows",
                disabled=ledger_df.empty,
                use_container_width=True,
            ):
                before_n = len(trades)
                trades = [
                    t for t in trades
                    if str(t.get("status", "")).upper() in CLOSED_STATUSES
                ]
                removed_n = before_n - len(trades)
                _save_ledger_trades(trades, f"Remove {removed_n} unclosed rows")
                st.success(f"Removed {removed_n} unclosed rows.")
                st.rerun()

        if not ledger_df.empty:
            b_col1, b_col2 = st.columns(2)
            with b_col1:
                del_dates = st.multiselect(
                    "Select Date(s) to Delete",
                    options=sorted(ledger_df["Date"].unique().tolist(), reverse=True),
                    placeholder="Pick dates...",
                    key="clean_dates_sel",
                )
                if st.button("🗑️ Delete Selected Date(s)", disabled=(len(del_dates) == 0), use_container_width=True):
                    drop_ids = set(ledger_df[ledger_df["Date"].isin(del_dates)]["trade_id"].tolist())
                    trades = [t for t in trades if str(t.get("trade_id", "")) not in drop_ids]
                    _save_ledger_trades(trades, f"Delete {len(drop_ids)} rows for dates {del_dates}")
                    st.rerun()

            with b_col2:
                del_pages = st.multiselect(
                    "Select Page(s) to Delete",
                    options=sorted(ledger_df["Page"].unique().tolist()),
                    placeholder="Pick pages...",
                    key="clean_pages_sel",
                )
                if st.button("🗑️ Delete Selected Page(s)", disabled=(len(del_pages) == 0), use_container_width=True):
                    drop_ids = set(ledger_df[ledger_df["Page"].isin(del_pages)]["trade_id"].tolist())
                    trades = [t for t in trades if str(t.get("trade_id", "")) not in drop_ids]
                    _save_ledger_trades(trades, f"Delete {len(drop_ids)} rows from pages {del_pages}")
                    st.rerun()

with tab_ledger:
    if not ledger_df.empty:
        # Filter Dropdown Bar for Master Ledger
        lf1, lf2, lf3, lf4, lf5, lf6 = st.columns([1.3, 1.1, 1.3, 1.2, 1.2, 1.1])
        with lf1:
            f_pages = st.multiselect(
                "Filter Page",
                options=sorted(ledger_df["Page"].unique().tolist()),
                default=[],
                placeholder="All Pages",
                key="led_f_page",
            )
        with lf2:
            f_dates = st.multiselect(
                "Filter Date",
                options=sorted(ledger_df["Date"].unique().tolist(), reverse=True),
                default=[],
                placeholder="All Dates",
                key="led_f_date",
            )
        with lf3:
            f_symbols = st.multiselect(
                "Filter Symbol",
                options=sorted(ledger_df["Symbol"].unique().tolist()),
                default=[],
                placeholder="All Symbols",
                key="led_f_sym",
            )
        with lf4:
            f_holds = st.multiselect(
                "Hold Duration",
                options=sorted(ledger_df["Hold Duration"].unique().tolist()),
                default=[],
                placeholder="Intraday / Multi-Day",
                key="led_f_hold",
            )
        with lf5:
            f_outcomes = st.multiselect(
                "Target Outcome",
                options=sorted(ledger_df["Target Outcome"].unique().tolist()),
                default=[],
                placeholder="All Outcomes",
                key="led_f_out",
            )
        with lf6:
            f_statuses = st.multiselect(
                "Status",
                options=sorted(ledger_df["Status"].unique().tolist()),
                default=[],
                placeholder="All Statuses",
                key="led_f_stat",
            )

        filtered_ledger = ledger_df.copy()
        if f_pages:
            filtered_ledger = filtered_ledger[filtered_ledger["Page"].isin(f_pages)]
        if f_dates:
            filtered_ledger = filtered_ledger[filtered_ledger["Date"].isin(f_dates)]
        if f_symbols:
            filtered_ledger = filtered_ledger[filtered_ledger["Symbol"].isin(f_symbols)]
        if f_holds:
            filtered_ledger = filtered_ledger[filtered_ledger["Hold Duration"].isin(f_holds)]
        if f_outcomes:
            filtered_ledger = filtered_ledger[filtered_ledger["Target Outcome"].isin(f_outcomes)]
        if f_statuses:
            filtered_ledger = filtered_ledger[filtered_ledger["Status"].isin(f_statuses)]

        # Live Filtered Summary Strip
        f_closed = filtered_ledger[filtered_ledger["Is_Closed"]]
        f_realized = round(float(f_closed["Realized PnL (₹)"].sum()), 2) if not f_closed.empty else 0.0
        f_t1_hits = int(filtered_ledger["T1_Hit"].sum())
        f_t2_hits = int(filtered_ledger["T2_Hit"].sum())
        f_sl_hits = int(filtered_ledger["SL_Hit"].sum())
        st.caption(
            f"Showing **{len(filtered_ledger)} of {len(ledger_df)}** rows • "
            f"T1 Hits: **{f_t1_hits}** • T2 Hits: **{f_t2_hits}** • SL Hits: **{f_sl_hits}** • "
            f"Filtered Realized PnL: **₹{f_realized:+,.2f}** • 💡 *Tick 'Remove?' on any row below or use 1-click delete.*"
        )

        # 1-Click Quick-Delete Bar right in Live Ledger (no tab switching needed)
        has_active_filter = any([f_pages, f_dates, f_symbols, f_holds, f_outcomes, f_statuses])
        closed_mkt_cnt = int((~ledger_df["In_Mkt_Hrs"]).sum())
        qd1, qd2 = st.columns(2)
        with qd1:
            if st.button(
                f"🗑️ Delete Filtered Rows ({len(filtered_ledger)})",
                disabled=(not has_active_filter or filtered_ledger.empty),
                help="Select any Date / Page / Symbol / Status filter above, then click here to delete all matching rows in 1 click.",
                use_container_width=True,
                key="quick_del_filtered",
            ):
                drop_ids = set(filtered_ledger["trade_id"].astype(str).tolist())
                trades = [t for t in trades if str(t.get("trade_id", "")) not in drop_ids]
                _save_ledger_trades(trades, f"Delete {len(drop_ids)} filtered ledger rows")
                st.success(f"Deleted {len(drop_ids)} filtered rows and synced to GitHub.")
                st.rerun()
        with qd2:
            if st.button(
                f"🗑️ Delete Closed-Market / Holiday Rows ({closed_mkt_cnt})",
                type="primary" if closed_mkt_cnt > 0 else "secondary",
                disabled=(closed_mkt_cnt == 0),
                help="Removes rows recorded on NSE holidays (e.g. Dec 25), weekends, or outside 9:15 AM–3:30 PM IST.",
                use_container_width=True,
                key="quick_del_holiday",
            ):
                keep_ids = set(ledger_df[ledger_df["In_Mkt_Hrs"]]["trade_id"].astype(str).tolist())
                before_n = len(trades)
                trades = [t for t in trades if str(t.get("trade_id", "")) in keep_ids]
                removed_n = before_n - len(trades)
                _save_ledger_trades(trades, f"Clean {removed_n} holiday/after-hours rows")
                st.success(f"Deleted {removed_n} closed-market/holiday rows and synced to GitHub.")
                st.rerun()

        cols_show = [
            "#", "Time (IST)", "Cleared At (IST)", "Hold Duration", "Date", "Page", "Symbol",
            "Entry", "SL", "T1", "T2", "Latest Px", "Target Running", "Target Outcome", "Status",
            "Realized PnL (₹)", "Proj T1 PnL (₹)", "Notes"
        ]
        editable_df = filtered_ledger[["trade_id"] + cols_show].copy()
        editable_df.insert(1, "Remove?", False)

        edited_df = st.data_editor(
            editable_df,
            column_config={
                "trade_id": None,
                "Remove?": st.column_config.CheckboxColumn("Remove?", help="Tick rows you want to delete", default=False),
            },
            disabled=cols_show,
            use_container_width=True,
            hide_index=True,
            key="master_ledger_editor",
        )

        checked_to_remove = edited_df[edited_df["Remove?"]]["trade_id"].tolist()
        if checked_to_remove:
            if st.button(
                f"🗑️ Delete {len(checked_to_remove)} Checked Row(s) & Save to GitHub",
                type="primary",
            ):
                drop_set = set(checked_to_remove)
                trades = [t for t in trades if str(t.get("trade_id", "")) not in drop_set]
                _save_ledger_trades(trades, f"Manually removed {len(drop_set)} rows")
                st.success(f"Removed {len(drop_set)} selected rows and synced to GitHub.")
                st.rerun()

        o1, o2, o3, o4 = st.columns([2.3, 1.3, 1.2, 1.2])
        with o1:
            idx_map = {
                i: f"#{i} | [{t.get('source_page')}] {t.get('symbol')} | Ent ₹{t.get('entry')} | [{t.get('status')}]"
                for i, t in enumerate(trades)
            }
            pick_i = st.selectbox("Select Ledger Row to Override Outcome", options=list(idx_map.keys()), format_func=lambda i: idx_map[i], key="ov_i")
        with o2:
            ov_status = st.selectbox("Status", ["AUTO_TRACKED", "CARRIED_FWD", "T1_HIT", "T2_HIT", "SL_HIT", "EOD_CLOSED", "TIME_EXIT", "SKIPPED"], key="ov_st")
        with o3:
            ov_px = st.number_input("Exit Price (₹)", min_value=0.0, max_value=100000.0, value=_safe_float(trades[pick_i].get("exit_price"), 0.0), step=0.05, key="ov_px")
        with o4:
            st.markdown("<br>", unsafe_allow_html=True)
            if st.button("Update Row", use_container_width=True):
                trades[pick_i]["status"] = ov_status
                trades[pick_i]["exit_price"] = ov_px if ov_px > 0 else None
                if ov_status in CLOSED_STATUSES and not trades[pick_i].get("cleared_at_ist"):
                    trades[pick_i]["cleared_at_ist"] = _now_ist().strftime("%Y-%m-%d %H:%M:%S")
                if ov_status == "T1_HIT":
                    trades[pick_i]["t1_hit"] = True
                    trades[pick_i]["target_status"] = "T1_TARGET_HIT"
                elif ov_status == "T2_HIT":
                    trades[pick_i]["t1_hit"] = True
                    trades[pick_i]["t2_hit"] = True
                    trades[pick_i]["target_status"] = "T2_TARGET_HIT"
                elif ov_status == "SL_HIT":
                    trades[pick_i]["sl_hit"] = True
                    trades[pick_i]["target_status"] = "SL_BREACHED"
                _save_ledger_trades(trades, f"Override #{pick_i} -> {ov_status}")
                st.rerun()

        if not closed_df.empty:
            cum_series = closed_df["Realized PnL (₹)"].cumsum().reset_index(drop=True)
            fig = go.Figure()
            fig.add_trace(go.Scatter(x=list(range(1, len(cum_series) + 1)), y=cum_series, mode="lines+markers", name="Cumulative Realized PnL (₹)"))
            fig.add_hline(y=0, line_dash="dash", line_color="#888888")
            fig.update_layout(template="plotly_dark", height=280, margin=dict(l=10, r=20, t=20, b=20))
            st.plotly_chart(fig, use_container_width=True)
    else:
        st.info("No setups in the ledger yet. Open any scanner page during market hours or upload a backup in the Add / Cleanup / Excel tab.")

with tab_score:
    st.markdown("---")
    st.markdown("### 📅 Period Rollups (Day / Week / Month / Year) & Intraday vs. Carry-Forward Analysis")
    t_roll, t_hold = st.tabs([
        "📊 Day / Week / Month / Year Rollups",
        "⏱️ Intraday vs. Next-Day / Weekly Clearance",
    ])
    with t_roll:
        if ledger_df.empty:
            st.info("No data for period rollups yet.")
        else:
            r1, r2 = st.columns(2)
            with r1:
                st.markdown("#### Daily Rollup (By Entry Date)")
                st.dataframe(_rollup_table(ledger_df, "Date"), use_container_width=True, hide_index=True)
                st.markdown("#### Monthly Rollup")
                st.dataframe(_rollup_table(ledger_df, "Month"), use_container_width=True, hide_index=True)
            with r2:
                st.markdown("#### Weekly Rollup")
                st.dataframe(_rollup_table(ledger_df, "Week"), use_container_width=True, hide_index=True)
                st.markdown("#### Yearly Rollup")
                st.dataframe(_rollup_table(ledger_df, "Year"), use_container_width=True, hide_index=True)

    with t_hold:
        if ledger_df.empty:
            st.info("No setups to analyze yet. Click '⚡ Reconcile Pending' to replay historical candles and populate clearance durations.")
        else:
            h_col1, h_col2 = st.columns(2)
            with h_col1:
                st.markdown("#### Accuracy by Hold Duration (Same-Day vs. Next-Day vs. Weekly)")
                st.dataframe(_rollup_table(ledger_df, "Hold Duration"), use_container_width=True, hide_index=True)
            with h_col2:
                st.markdown("#### Daily Rollup (By Actual Cleared Date)")
                st.dataframe(_rollup_table(ledger_df, "Cleared Date"), use_container_width=True, hide_index=True)


with tab_settings:
    st.markdown("### ⚙️ Tracking & Auto-Sync Settings")
    sc1, sc2, sc3, sc4 = st.columns([1.2, 1.3, 1.4, 1.5])
    with sc1:
        st.selectbox(f"📦 Default Lots (1 Lot = {LOT_SIZE})", [1, 2, 4, 8], index=0, key="ledger_default_lots")
        st.selectbox(
            "⚡ Unhit Pending Policy",
            ["Close at EOD / Latest Px", "Carry Forward to Next Day/Week"],
            index=0,
            key="ledger_unhit_mode",
            help="When clicking Reconcile Pending: either close unhit trades at EOD/latest price or mark them CARRIED_FWD.",
        )
    with sc2:
        st.checkbox("Auto-Record All Pages", value=auto_all_pages, key="auto_record_all_pages")
        st.checkbox("Market Hours Only (9:15–15:30)", value=only_mkt_hours, key="only_market_hours_ledger")
    with sc3:
        st.checkbox("Auto-Add Pulled Setups to Ledger", value=auto_promote, key="auto_promote_to_ledger")
    with sc4:
        st.checkbox("Auto-Fetch Prices & Check T1/T2/SL", value=auto_fetch_px, key="auto_fetch_prices_in_ledger")
        st.checkbox("Auto-Close Status on T1/T2/SL Hit", value=auto_close_targets, key="auto_close_on_target_or_sl")
    st.markdown("---")
    st.markdown("### 📡 Raw market_tracker_log.csv Feed")

    if tracker_df.empty:
        st.info("No tracker log rows yet.")
    else:
        raw_sorted = tracker_df.sort_values("recorded_at_ist", ascending=False).copy()
        rf1, rf2, rf3, rf4 = st.columns([1.5, 1.3, 1.5, 1.2])
        with rf1:
            raw_pages = st.multiselect(
                "Filter Page",
                options=sorted(raw_sorted["page"].dropna().astype(str).unique().tolist()),
                default=[],
                placeholder="All Pages",
                key="raw_f_page",
            )
        with rf2:
            raw_cats = st.multiselect(
                "Filter Category",
                options=sorted(raw_sorted["category"].dropna().astype(str).unique().tolist()),
                default=[],
                placeholder="All Categories",
                key="raw_f_cat",
            )
        with rf3:
            raw_syms = st.multiselect(
                "Filter Symbol",
                options=sorted(raw_sorted["symbol"].dropna().astype(str).unique().tolist()),
                default=[],
                placeholder="All Symbols",
                key="raw_f_sym",
            )
        with rf4:
            st.markdown("<br>", unsafe_allow_html=True)
            hide_audit_rows = st.checkbox("Hide PAGE_AUDIT heartbeats", value=True, key="raw_hide_audit")

        if hide_audit_rows and "category" in raw_sorted.columns:
            raw_sorted = raw_sorted[raw_sorted["category"].astype(str) != "PAGE_AUDIT"]
        if raw_pages:
            raw_sorted = raw_sorted[raw_sorted["page"].astype(str).isin(raw_pages)]
        if raw_cats:
            raw_sorted = raw_sorted[raw_sorted["category"].astype(str).isin(raw_cats)]
        if raw_syms:
            raw_sorted = raw_sorted[raw_sorted["symbol"].astype(str).isin(raw_syms)]

        st.caption(f"Showing **{len(raw_sorted)}** filtered tracker rows")
        st.dataframe(raw_sorted, use_container_width=True, hide_index=True)

if market_open:
    end_of_page_auto_record("App_And_Profit_Analyser")
