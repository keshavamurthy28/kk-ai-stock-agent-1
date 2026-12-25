from __future__ import annotations

import base64
from datetime import datetime, time as dt_time
import json
import os
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import streamlit as st

from utils.market_helpers import five_min_bucket, is_nse_trading_day

IST_ZONE = ZoneInfo("Asia/Kolkata")
LEDGER_JSON_PATH = Path("data/profit_analyser_ledger.json")
TRACKER_CSV_PATH = Path("data/market_tracker_log.csv")
LOT_SIZE = 65
IGNORE_TOKENS = {"", "NONE", "NAN", "NULL", "WAIT", "SKIP", "NO_TRADE", "NEUTRAL"}

PAGE_ALIAS_MAP = {
    "app": "Home_Dashboard",
    "global_macro_&_news_shock_radar": "Macro_Radar_Top_Picks",
    "graph_advanced_smc_terminal": "Advanced_SMC_Terminal",
    "index_options_alpha_sniper": "Index_Options_Alpha_Sniper",
    "intraday_app": "Intraday_Scanner",
    "sector_rotation_scanner": "Sector_Rotation_Scanner",
    "smart_money_pulse": "Smart_Money_Pulse",
    "night_before_prep_scanner": "Night_Before_Prep_Scanner",
    "matched_super_signal_page": "Matched_Super_Signal",
    "mudra_rendezvous_callout_terminal": "MUDRA_Rendezvous_Terminal",
    "prime_2-5_intraday_sniper": "Prime_2_5_Intraday_Sniper",
    "daily_top_2_picks": "Daily_Top_2_Picks",
    "cnbc_top20_momentum_scanner": "CNBC_Top20_Momentum",
    "morning_desk_top_picks": "Morning_Desk_Top_Picks",
    "volume_surge_scanner": "Volume_Surge_Scanner",
    "multi_stock_breakout_scanner": "Multi_Stock_Breakout",
    "live_market_spurt_scanner": "Live_Market_Spurt",
    "institutional_bulk_deals": "Institutional_Bulk_Deals",
    "fii_stock_tracker": "FII_Stock_Tracker",
    "stocks_of_the_day": "Stocks_Of_The_Day",
    "app_and_profit_analyser": "App_And_Profit_Analyser",
    "nse_live_spurt_scraper": "NSE_Live_Spurt_Scraper",
}


def _now_ist() -> datetime:
    return datetime.now(IST_ZONE)


def _is_market_open_ist(dt_ist: datetime | None = None) -> bool:
    """Returns True strictly during NSE market hours: trading day, 09:15 AM to 03:30 PM IST."""
    dt = dt_ist or _now_ist()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST_ZONE)
    else:
        dt = dt.astimezone(IST_ZONE)
    return is_nse_trading_day(dt.date()) and dt_time(9, 15) <= dt.time() <= dt_time(15, 30)


def _is_valid_market_ts(ts_raw: Any) -> bool:
    """Validates that a timestamp string falls within Mon-Fri 09:15 - 15:30 IST."""
    clean = str(ts_raw or "").replace(" IST", "").strip()
    if not clean:
        return False
    ts = pd.to_datetime(clean, errors="coerce")
    if pd.isna(ts):
        return False
    dt_ist = ts.tz_localize(IST_ZONE) if ts.tzinfo is None else ts.tz_convert(IST_ZONE)
    return _is_market_open_ist(dt_ist)


def canonical_page_name(raw_name: str) -> str:
    clean = str(raw_name or "Unknown_Page").strip()
    if not clean:
        return "Unknown_Page"
    key = clean.lower().replace(" ", "_").replace("-", "_")
    if key in PAGE_ALIAS_MAP:
        return PAGE_ALIAS_MAP[key]
    return clean.replace(" ", "_")


def _safe_float(val: Any, default: float = 0.0) -> float:
    num = pd.to_numeric(val, errors="coerce")
    return float(num) if pd.notna(num) else default


def _safe_int(val: Any, default: int = LOT_SIZE) -> int:
    num = pd.to_numeric(val, errors="coerce")
    return int(num) if pd.notna(num) and num > 0 else default


def _is_option_symbol(sym: str) -> bool:
    s = str(sym or "").upper().strip()
    return s.endswith("_CE") or s.endswith("_PE") or s.endswith("CE") or s.endswith("PE")


def _gh_config() -> tuple[bool, str, str, str]:
    token = ""
    repo = "keshavamurthy28/kk-ai-stock-agent-1"
    branch = "main"
    try:
        token = str(st.secrets.get("GITHUB_TOKEN") or st.secrets.get("GH_TOKEN") or "").strip()
        repo = str(st.secrets.get("GITHUB_REPO") or repo).strip()
        branch = str(st.secrets.get("GITHUB_BRANCH") or branch).strip()
    except Exception:
        pass
    if not token:
        token = str(os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or "").strip()
    return bool(token), repo, branch, token


def _fetch_ledger_from_github() -> list[dict[str, Any]]:
    has_tok, repo, branch, token = _gh_config()
    if not has_tok:
        return []
    url = f"https://api.github.com/repos/{repo}/contents/{LEDGER_JSON_PATH.as_posix()}?ref={branch}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=12)
        if resp.status_code == 200:
            payload = resp.json()
            raw_b64 = payload.get("content", "")
            decoded = base64.b64decode(raw_b64).decode("utf-8")
            data = json.loads(decoded)
            return data if isinstance(data, list) else []
    except Exception:
        pass
    return []


def _push_file_to_github(file_path: Path, content_str: str, commit_msg: str) -> bool:
    has_tok, repo, branch, token = _gh_config()
    if not has_tok or not st.session_state.get("auto_sync_github_ledger", True):
        return False

    api_url = f"https://api.github.com/repos/{repo}/contents/{file_path.as_posix()}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    sha = None
    try:
        get_resp = requests.get(f"{api_url}?ref={branch}", headers=headers, timeout=10)
        if get_resp.status_code == 200:
            sha = get_resp.json().get("sha")
    except Exception:
        pass

    body: dict[str, Any] = {
        "message": commit_msg,
        "content": base64.b64encode(content_str.encode("utf-8")).decode("utf-8"),
        "branch": branch,
    }
    if sha:
        body["sha"] = sha

    try:
        put_resp = requests.put(api_url, headers=headers, json=body, timeout=15)
        return put_resp.status_code in (200, 201)
    except Exception:
        return False


def _load_ledger_trades(pull_remote: bool = False) -> list[dict[str, Any]]:
    local_trades: list[dict[str, Any]] = []
    if LEDGER_JSON_PATH.exists():
        try:
            raw = json.loads(LEDGER_JSON_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                local_trades = raw
        except Exception:
            local_trades = []

    if pull_remote:
        remote_trades = _fetch_ledger_from_github()
        if remote_trades:
            return _merge_trades_by_id(local_trades, remote_trades)
    return local_trades


def _save_ledger_trades(trades: list[dict[str, Any]], commit_msg: str = "Update permanent ledger") -> None:
    LEDGER_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(trades, indent=2, default=str)
    LEDGER_JSON_PATH.write_text(serialized, encoding="utf-8")
    _push_file_to_github(LEDGER_JSON_PATH, serialized, commit_msg)


def _load_tracker_df() -> pd.DataFrame:
    if TRACKER_CSV_PATH.exists():
        try:
            return pd.read_csv(TRACKER_CSV_PATH)
        except Exception:
            pass
    return pd.DataFrame()


def purge_after_hours_tracker_rows() -> int:
    """Removes any rows outside Mon-Fri 09:15-15:30 IST from market_tracker_log.csv."""
    df = _load_tracker_df()
    if df.empty or "recorded_at_ist" not in df.columns:
        return 0
    before_n = len(df)
    valid_mask = df["recorded_at_ist"].apply(_is_valid_market_ts)
    clean_df = df[valid_mask].copy()
    removed_n = before_n - len(clean_df)
    if removed_n > 0:
        TRACKER_CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
        clean_df.to_csv(TRACKER_CSV_PATH, index=False)
    return removed_n


def _bucket_dedup_key(item: dict[str, Any]) -> tuple[str, str, str, str] | None:
    """Returns (5m_bucket_ist, canonical_page, symbol, side) for time-window dedup."""
    tid = str(item.get("trade_id") or "").strip()
    if tid.startswith(("MAN_", "IMP_")):
        return None
    sym = str(item.get("symbol") or "").strip().upper()
    pg = canonical_page_name(str(item.get("source_page") or ""))
    side = str(item.get("side") or "BUY").strip().upper()
    ts_raw = str(item.get("bucket_ist") or item.get("recorded_at_ist") or "").replace(" IST", "").strip()
    ts = pd.to_datetime(ts_raw, errors="coerce")
    if pd.isna(ts) or not sym:
        return None
    dt_ist = ts.tz_localize(IST_ZONE) if ts.tzinfo is None else ts.tz_convert(IST_ZONE)
    return (five_min_bucket(dt_ist), pg, sym, side)


def deduplicate_trades_by_bucket(trades: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Keeps distinct time-bucket triggers while collapsing same-5m-window duplicates."""
    kept: list[dict[str, Any]] = []
    seen_buckets: dict[tuple[str, str, str, str], int] = {}
    closed_set = {"T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT", "EOD_CLOSED", "SKIPPED"}

    for item in trades:
        bkey = _bucket_dedup_key(item)
        if bkey is None:
            kept.append(item)
            continue
        if bkey not in seen_buckets:
            seen_buckets[bkey] = len(kept)
            kept.append(item)
        else:
            idx = seen_buckets[bkey]
            curr_st = str(kept[idx].get("status", "")).upper()
            new_st = str(item.get("status", "")).upper()
            if curr_st not in closed_set and new_st in closed_set:
                kept[idx] = item

    removed = len(trades) - len(kept)
    return kept, removed


def _merge_trades_by_id(
    existing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    bucket_to_id: dict[tuple[str, str, str, str], str] = {}
    for item in existing:
        tid = str(item.get("trade_id") or "").strip()
        if tid:
            by_id[tid] = dict(item)
            bkey = _bucket_dedup_key(item)
            if bkey is not None and bkey not in bucket_to_id:
                bucket_to_id[bkey] = tid

    only_mkt = bool(st.session_state.get("only_market_hours_ledger", True))

    for item in incoming:
        tid = str(item.get("trade_id") or "").strip()
        if not tid:
            continue
        bkey = _bucket_dedup_key(item)
        matched_tid = tid if tid in by_id else (bucket_to_id.get(bkey) if bkey is not None else None)
        if matched_tid and matched_tid in by_id:
            # Preserve existing outcome/status if already closed or updated
            curr = by_id[matched_tid]
            if str(curr.get("status", "")).upper() in ("T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT", "EOD_CLOSED", "SKIPPED"):
                continue
            for k, v in item.items():
                if curr.get(k) in (None, "", 0, 0.0) and v not in (None, "", 0, 0.0):
                    curr[k] = v
        else:
            # Block brand-new after-hours auto-tracked entries when Market Hours Only is active
            ts_check = item.get("recorded_at_ist") or item.get("bucket_ist")
            if only_mkt and not tid.startswith(("MAN_", "IMP_")) and not _is_valid_market_ts(ts_check):
                continue
            by_id[tid] = dict(item)
            if bkey is not None:
                bucket_to_id[bkey] = tid

    merged = list(by_id.values())
    merged.sort(key=lambda x: str(x.get("recorded_at_ist", "")), reverse=True)
    return merged


def evaluate_target_progress(
    trades: list[dict[str, Any]],
    tracker_df: pd.DataFrame,
    auto_close_on_target_or_sl: bool = True,
    fetched_prices: dict[str, float] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Updates latest/max/min prices and evaluates whether T1, T2, or SL was hit."""
    if not trades:
        return trades, False

    px_lookup: dict[str, float] = dict(fetched_prices or {})
    if tracker_df is not None and not tracker_df.empty:
        for _, r in tracker_df.iterrows():
            sym = str(r.get("symbol") or r.get("Symbol") or "").strip().upper()
            px = _safe_float(r.get("last_observed_px") or r.get("ltp") or r.get("entry"), 0.0)
            if sym and px > 0:
                if _is_option_symbol(sym) and px > 5000:
                    continue
                px_lookup[sym] = px

    changed = False
    for t in trades:
        status = str(t.get("status", "OPEN")).upper()
        if status in ("T2_HIT", "SL_HIT", "TIME_EXIT", "SKIPPED"):
            continue
        if status == "T1_HIT" and auto_close_on_target_or_sl:
            continue

        sym = str(t.get("symbol") or "").strip().upper()
        curr_px = px_lookup.get(sym, 0.0)
        if curr_px <= 0:
            continue

        entry = _safe_float(t.get("entry"), 0.0)
        sl = _safe_float(t.get("sl"), 0.0)
        t1 = _safe_float(t.get("t1"), 0.0)
        t2 = _safe_float(t.get("t2"), 0.0)
        side = str(t.get("side", "BUY")).upper()
        is_short = "SELL" in side or "SHORT" in side

        prev_obs = _safe_float(t.get("last_observed_px"), entry)
        if round(curr_px, 2) != round(prev_obs, 2):
            t["last_observed_px"] = round(curr_px, 2)
            changed = True

        max_px = max(_safe_float(t.get("max_seen_px"), entry), curr_px)
        min_px = min(_safe_float(t.get("min_seen_px"), entry), curr_px) if entry > 0 else curr_px
        t["max_seen_px"] = round(max_px, 2)
        t["min_seen_px"] = round(min_px, 2)

        if entry <= 0:
            continue

        if not is_short:
            if t2 > 0 and curr_px >= t2:
                t["t1_hit"] = True
                t["t2_hit"] = True
                t["target_status"] = "T2_TARGET_HIT"
                if auto_close_on_target_or_sl:
                    t["status"] = "T2_HIT"
                    t["exit_price"] = round(curr_px, 2)
                changed = True
            elif t1 > 0 and curr_px >= t1 and not t.get("t1_hit"):
                t["t1_hit"] = True
                t["target_status"] = "T1_TARGET_HIT"
                if auto_close_on_target_or_sl:
                    t["status"] = "T1_HIT"
                    t["exit_price"] = round(curr_px, 2)
                changed = True
            elif sl > 0 and curr_px <= sl and not t.get("t1_hit"):
                t["sl_hit"] = True
                t["target_status"] = "SL_BREACHED"
                if auto_close_on_target_or_sl:
                    t["status"] = "SL_HIT"
                    t["exit_price"] = round(curr_px, 2)
                changed = True
        else:
            if t2 > 0 and curr_px <= t2:
                t["t1_hit"] = True
                t["t2_hit"] = True
                t["target_status"] = "T2_TARGET_HIT"
                if auto_close_on_target_or_sl:
                    t["status"] = "T2_HIT"
                    t["exit_price"] = round(curr_px, 2)
                changed = True
            elif t1 > 0 and curr_px <= t1 and not t.get("t1_hit"):
                t["t1_hit"] = True
                t["target_status"] = "T1_TARGET_HIT"
                if auto_close_on_target_or_sl:
                    t["status"] = "T1_HIT"
                    t["exit_price"] = round(curr_px, 2)
                changed = True
            elif sl > 0 and curr_px >= sl and not t.get("t1_hit"):
                t["sl_hit"] = True
                t["target_status"] = "SL_BREACHED"
                if auto_close_on_target_or_sl:
                    t["status"] = "SL_HIT"
                    t["exit_price"] = round(curr_px, 2)
                changed = True

    return trades, changed


def end_of_page_auto_record(
    page_name: str,
    picks: list[dict[str, Any]] | None = None,
    force: bool = False,
) -> None:
    """
    Called at the bottom of every scanner page.
    Strictly records ONLY during NSE market hours (Mon-Fri, 09:15 AM - 03:30 PM IST)
    unless force=True is explicitly passed.
    """
    if not st.session_state.get("auto_record_all_pages", True):
        return

    now_ist = _now_ist()
    if not force and not _is_market_open_ist(now_ist):
        return

    pg = canonical_page_name(page_name)
    ts_str = now_ist.strftime("%Y-%m-%d %H:%M:%S")
    bucket_str = now_ist.strftime("%Y-%m-%d %H:%M")
    date_tag = now_ist.strftime("%Y%m%d")
    time_tag = now_ist.strftime("%H%M%S")

    rows_to_log: list[dict[str, Any]] = []
    source_items = picks if picks is not None else st.session_state.get("live_scanner_picks", {}).get(pg, [])

    if isinstance(source_items, list):
        for item in source_items:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("symbol") or item.get("ticker") or "").strip().upper()
            if sym in IGNORE_TOKENS or len(sym) < 2:
                continue
            entry = _safe_float(item.get("entry") or item.get("ltp") or item.get("price"), 0.0)
            if entry <= 0:
                continue
            side = str(item.get("side") or "BUY").upper()
            is_short = "SELL" in side or "SHORT" in side
            sl = _safe_float(item.get("sl"), round(entry * (1.02 if is_short else 0.98), 2))
            t1 = _safe_float(item.get("t1"), round(entry * (0.97 if is_short else 1.03), 2))
            t2 = _safe_float(item.get("t2"), round(entry * (0.94 if is_short else 1.06), 2))
            rows_to_log.append({
                "recorded_at_ist": ts_str,
                "bucket_ist": bucket_str,
                "page": pg,
                "category": "SCANNER_SIGNAL",
                "symbol": sym,
                "side": "SELL" if is_short else "BUY",
                "entry": entry,
                "sl": sl,
                "t1": t1,
                "t2": t2,
                "ltp": entry,
                "trade_id": f"TRK_{date_tag}_{time_tag}_{pg}_{sym}",
                "notes": str(item.get("notes") or f"Auto-recorded from {pg}"),
            })

    if not rows_to_log:
        return

    TRACKER_CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    new_df = pd.DataFrame(rows_to_log)
    if TRACKER_CSV_PATH.exists():
        try:
            old_df = pd.read_csv(TRACKER_CSV_PATH)
            combined = pd.concat([old_df, new_df], ignore_index=True)
            combined = combined.drop_duplicates(subset=["bucket_ist", "page", "symbol"], keep="last")
        except Exception:
            combined = new_df
    else:
        combined = new_df

    combined.to_csv(TRACKER_CSV_PATH, index=False)


def publish_page_picks(
    page_name: str,
    picks: list[dict[str, Any]] | None = None,
    force: bool = False,
    **kwargs: Any,
) -> None:
    """
    Publishes a scanner page's picks into session_state and triggers
    market-hours auto-recording to market_tracker_log.csv.
    """
    pg = canonical_page_name(page_name)
    if "live_scanner_picks" not in st.session_state or not isinstance(st.session_state["live_scanner_picks"], dict):
        st.session_state["live_scanner_picks"] = {}

    if picks is not None:
        st.session_state["live_scanner_picks"][pg] = list(picks)

    end_of_page_auto_record(page_name=pg, picks=picks, force=force)
