from __future__ import annotations

import base64
from datetime import datetime, time as dt_time
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import streamlit as st

IST_ZONE = ZoneInfo("Asia/Kolkata")
TRACKER_CSV_PATH = Path("data/market_tracker_log.csv")
LEDGER_JSON_PATH = Path("data/profit_analyser_ledger.json")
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

ALL_PAGE_NAMES: tuple[str, ...] = (
    "Home_Terminal",
    "0000_Graph_Advanced_SMC_Terminal",
    "0001_Index_Options_Alpha_Sniper",
    "0002_Index",
    "00_Global_Macro_&_News_Shock_Radar",
    "02_Intraday_app",
    "02_Sector_Rotation_Scanner",
    "02_Smart_Money_Pulse",
    "03_Night_Before_Prep_Scanner",
    "04_Matched_Super_Signal_Page",
    "05_MUDRA_Rendezvous_Callout_Terminal",
    "05_PRIME_2-5_INTRADAY_SNIPER",
    "06_Bearish",
    "06_Daily_Top_2_Picks",
    "07_CNBC_Top20_Momentum_Scanner",
    "08_Morning_Desk_Top_Picks",
    "08_Volume_Surge_Scanner",
    "09_Multi_Stock_Breakout_Scanner",
    "10_Live_Market_Spurt_Scanner",
    "12_Institutional_Bulk_Deals",
    "13_FII_Stock_Tracker",
    "App_And_Profit_Analyser",
)

PAGE_ALIASES: dict[str, str] = {
    "app.py": "Home_Terminal",
    "Home_Terminal": "Home_Terminal",
    "Home Terminal": "Home_Terminal",
    "0000_Graph Advanced_SMC_Terminal.py": "0000_Graph_Advanced_SMC_Terminal",
    "0000_Graph_Advanced_SMC_Terminal": "0000_Graph_Advanced_SMC_Terminal",
    "0001_Index_Options_Alpha_Sniper.py": "0001_Index_Options_Alpha_Sniper",
    "0001_Index_Options_Alpha_Sniper": "0001_Index_Options_Alpha_Sniper",
    "Index Options Alpha Sniper": "0001_Index_Options_Alpha_Sniper",
    "0002_Index.py": "0002_Index",
    "0002_Index": "0002_Index",
    "Index": "0002_Index",
    "00_Global_Macro_&_News_Shock_Radar.py": "00_Global_Macro_&_News_Shock_Radar",
    "00_Global_Macro_&_News_Shock_Radar": "00_Global_Macro_&_News_Shock_Radar",
    "02_Intraday_app.py": "02_Intraday_app",
    "02_Intraday_app": "02_Intraday_app",
    "Intraday app": "02_Intraday_app",
    "02_Sector_Rotation_Scanner.py": "02_Sector_Rotation_Scanner",
    "02_Sector_Rotation_Scanner": "02_Sector_Rotation_Scanner",
    "Sector Rotation Scanner": "02_Sector_Rotation_Scanner",
    "02_Smart_Money_Pulse.py": "02_Smart_Money_Pulse",
    "02_Smart_Money_Pulse": "02_Smart_Money_Pulse",
    "Smart Money Pulse": "02_Smart_Money_Pulse",
    "03_Night_Before_Prep_Scanner.py": "03_Night_Before_Prep_Scanner",
    "03_Night_Before_Prep_Scanner": "03_Night_Before_Prep_Scanner",
    "Night Before Prep Scanner": "03_Night_Before_Prep_Scanner",
    "04_Matched_Super_Signal_Page.py": "04_Matched_Super_Signal_Page",
    "04_Matched_Super_Signal_Page": "04_Matched_Super_Signal_Page",
    "Matched Super Signal Page": "04_Matched_Super_Signal_Page",
    "05_MUDRA_Rendezvous_Callout_Terminal.py": "05_MUDRA_Rendezvous_Callout_Terminal",
    "05_MUDRA_Rendezvous_Callout_Terminal": "05_MUDRA_Rendezvous_Callout_Terminal",
    "MUDRA Rendezvous Callout Terminal": "05_MUDRA_Rendezvous_Callout_Terminal",
    "05_PRIME_2-5_INTRADAY_SNIPER.py": "05_PRIME_2-5_INTRADAY_SNIPER",
    "05_PRIME_2-5_INTRADAY_SNIPER": "05_PRIME_2-5_INTRADAY_SNIPER",
    "PRIME 2-5 INTRADAY SNIPER": "05_PRIME_2-5_INTRADAY_SNIPER",
    "06_Bearish.py": "06_Bearish",
    "06_Bearish": "06_Bearish",
    "Bearish": "06_Bearish",
    "06_Daily_Top_2_Picks.py": "06_Daily_Top_2_Picks",
    "06_Daily_Top_2_Picks": "06_Daily_Top_2_Picks",
    "Daily Top 2 Picks": "06_Daily_Top_2_Picks",
    "07_CNBC_Top20_Momentum_Scanner.py": "07_CNBC_Top20_Momentum_Scanner",
    "07_CNBC_Top20_Momentum_Scanner": "07_CNBC_Top20_Momentum_Scanner",
    "CNBC Top20 Momentum Scanner": "07_CNBC_Top20_Momentum_Scanner",
    "08_Morning_Desk_Top_Picks.py": "08_Morning_Desk_Top_Picks",
    "08_Morning_Desk_Top_Picks": "08_Morning_Desk_Top_Picks",
    "Morning Desk Top Picks": "08_Morning_Desk_Top_Picks",
    "08_Volume_Surge_Scanner.py": "08_Volume_Surge_Scanner",
    "08_Volume_Surge_Scanner": "08_Volume_Surge_Scanner",
    "Volume Surge Scanner": "08_Volume_Surge_Scanner",
    "09_Multi_Stock_Breakout_Scanner.py": "09_Multi_Stock_Breakout_Scanner",
    "09_Multi_Stock_Breakout_Scanner": "09_Multi_Stock_Breakout_Scanner",
    "Multi Stock Breakout Scanner": "09_Multi_Stock_Breakout_Scanner",
    "10_Live_Market_Spurt_Scanner.py": "10_Live_Market_Spurt_Scanner",
    "10_Live_Market_Spurt_Scanner": "10_Live_Market_Spurt_Scanner",
    "Live Market Spurt Scanner": "10_Live_Market_Spurt_Scanner",
    "12_Institutional_Bulk_Deals.py": "12_Institutional_Bulk_Deals",
    "12_Institutional_Bulk_Deals": "12_Institutional_Bulk_Deals",
    "Institutional Bulk Deals": "12_Institutional_Bulk_Deals",
    "13_FII_Stock_Tracker.py": "13_FII_Stock_Tracker",
    "13_FII_Stock_Tracker": "13_FII_Stock_Tracker",
    "FII Stock Tracker": "13_FII_Stock_Tracker",
    "99_App_And_Profit_Analyser.py": "App_And_Profit_Analyser",
    "App_And_Profit_Analyser": "App_And_Profit_Analyser",
}

PAGE_SESSION_KEYS: dict[str, tuple[str, ...]] = {
    "Home_Terminal": ("recent_logged_picks", "master_picks", "home_picks"),
    "0000_Graph_Advanced_SMC_Terminal": ("smc_setups", "smc_picks"),
    "0001_Index_Options_Alpha_Sniper": ("alpha_picks", "options_sniper_picks"),
    "0002_Index": ("index_picks",),
    "00_Global_Macro_&_News_Shock_Radar": ("macro_picks",),
    "02_Intraday_app": ("intraday_picks",),
    "02_Sector_Rotation_Scanner": ("sector_picks",),
    "02_Smart_Money_Pulse": ("smart_money_picks",),
    "03_Night_Before_Prep_Scanner": ("night_prep_picks",),
    "04_Matched_Super_Signal_Page": ("super_signal_picks",),
    "05_MUDRA_Rendezvous_Callout_Terminal": ("mudra_picks",),
    "05_PRIME_2-5_INTRADAY_SNIPER": ("prime_sniper_picks",),
    "06_Bearish": ("bearish_picks",),
    "06_Daily_Top_2_Picks": ("daily_top2_picks",),
    "07_CNBC_Top20_Momentum_Scanner": ("cnbc_top20_picks", "momentum_picks"),
    "08_Morning_Desk_Top_Picks": ("morning_desk_picks",),
    "08_Volume_Surge_Scanner": ("volume_surge_picks",),
    "09_Multi_Stock_Breakout_Scanner": ("multi_breakout_picks", "breakout_picks"),
    "10_Live_Market_Spurt_Scanner": ("live_spurt_picks", "spurt_picks"),
    "12_Institutional_Bulk_Deals": ("bulk_deals_picks",),
    "13_FII_Stock_Tracker": ("fii_stock_picks",),
}


def canonical_page_name(page_name: str) -> str:
    raw = str(page_name or "Unknown_Page").strip()
    if raw in PAGE_ALIASES:
        return PAGE_ALIASES[raw]
    cleaned = raw.replace(".py", "").strip().replace(" ", "_")
    return PAGE_ALIASES.get(cleaned, cleaned or "Unknown_Page")


def _now_ist() -> datetime:
    return datetime.now(IST_ZONE)


def _is_market_open_ist(dt_ist: datetime) -> bool:
    return dt_ist.weekday() < 5 and dt_time(9, 15) <= dt_ist.time() <= dt_time(15, 30)


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        if isinstance(val, str):
            cleaned = val.replace("₹", "").replace(",", "").replace("%", "").strip()
            if not cleaned:
                return default
            out = float(cleaned)
        else:
            out = float(val)
        return default if pd.isna(out) else out
    except Exception:
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(round(_safe_float(val, float(default))))
    except Exception:
        return default


def _gh_config() -> tuple[str | None, str, str, str]:
    try:
        token = st.secrets.get("GITHUB_TOKEN")
        repo = st.secrets.get("GITHUB_REPO", "keshavamurthy28/kk-ai-stock-agent-1")
        branch = st.secrets.get("GITHUB_BRANCH", "main")
        gh_path = st.secrets.get("GITHUB_LEDGER_PATH", "data/profit_analyser_ledger.json")
        return (str(token) if token else None, str(repo), str(branch), str(gh_path))
    except Exception:
        return (None, "keshavamurthy28/kk-ai-stock-agent-1", "main", "data/profit_analyser_ledger.json")


def _fetch_ledger_from_github() -> list[dict[str, Any]] | None:
    token, repo, branch, gh_path = _gh_config()
    if not token:
        return None
    url = f"https://api.github.com/repos/{repo}/contents/{gh_path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        res = requests.get(url, headers=headers, params={"ref": branch}, timeout=8)
        if res.status_code != 200:
            return None
        content_b64 = res.json().get("content", "")
        if not content_b64:
            return None
        decoded = base64.b64decode(content_b64).decode("utf-8")
        parsed = json.loads(decoded)
        return parsed if isinstance(parsed, list) else None
    except Exception:
        return None


def _sync_ledger_to_github(trades: list[dict[str, Any]], commit_msg: str) -> bool:
    token, repo, branch, gh_path = _gh_config()
    if not token:
        return False
    url = f"https://api.github.com/repos/{repo}/contents/{gh_path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    sha = None
    try:
        get_res = requests.get(url, headers=headers, params={"ref": branch}, timeout=8)
        if get_res.status_code == 200:
            sha = get_res.json().get("sha")
        encoded = base64.b64encode(json.dumps(trades, indent=2).encode("utf-8")).decode("utf-8")
        payload: dict[str, Any] = {
            "message": commit_msg,
            "content": encoded,
            "branch": branch,
        }
        if sha:
            payload["sha"] = sha
        put_res = requests.put(url, headers=headers, json=payload, timeout=12)
        return put_res.status_code in (200, 201)
    except Exception:
        return False


def _load_tracker_df() -> pd.DataFrame:
    if "market_tracker_df" in st.session_state and isinstance(st.session_state["market_tracker_df"], pd.DataFrame):
        df = st.session_state["market_tracker_df"].copy()
    elif TRACKER_CSV_PATH.exists():
        try:
            df = pd.read_csv(TRACKER_CSV_PATH)
        except Exception:
            df = pd.DataFrame(columns=TRACKER_COLUMNS)
    else:
        df = pd.DataFrame(columns=TRACKER_COLUMNS)

    for col in TRACKER_COLUMNS:
        if col not in df.columns:
            df[col] = None
    if not df.empty and "page" in df.columns:
        df["page"] = df["page"].apply(lambda p: canonical_page_name(str(p)) if pd.notna(p) else "")
    return df[TRACKER_COLUMNS]


def _save_tracker_df(df: pd.DataFrame) -> None:
    clean_df = df[TRACKER_COLUMNS].copy()
    if not clean_df.empty and "page" in clean_df.columns:
        clean_df["page"] = clean_df["page"].apply(lambda p: canonical_page_name(str(p)) if pd.notna(p) else "")
    st.session_state["market_tracker_df"] = clean_df
    try:
        TRACKER_CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
        clean_df.to_csv(TRACKER_CSV_PATH, index=False)
    except Exception:
        pass


def _merge_trades_by_id(primary: list[dict[str, Any]], secondary: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    for idx, t in enumerate(secondary):
        if not isinstance(t, dict):
            continue
        item = dict(t)
        if "source_page" in item:
            item["source_page"] = canonical_page_name(str(item["source_page"]))
        tid = str(item.get("trade_id") or f"ROW_{idx}_{item.get('recorded_at_ist', '')}_{item.get('symbol', '')}")
        if tid not in merged:
            order.append(tid)
        merged[tid] = item

    for idx, t in enumerate(primary):
        if not isinstance(t, dict):
            continue
        item = dict(t)
        if "source_page" in item:
            item["source_page"] = canonical_page_name(str(item["source_page"]))
        tid = str(item.get("trade_id") or f"ROW_{idx}_{item.get('recorded_at_ist', '')}_{item.get('symbol', '')}")
        if tid not in merged:
            order.append(tid)
        merged[tid] = item

    return [merged[k] for k in order]


def _load_ledger_trades(pull_remote: bool = False) -> list[dict[str, Any]]:
    session_trades = (
        st.session_state["profit_analyser_trades"]
        if "profit_analyser_trades" in st.session_state and isinstance(st.session_state["profit_analyser_trades"], list)
        else []
    )
    disk_trades: list[dict[str, Any]] = []
    if LEDGER_JSON_PATH.exists():
        try:
            raw = json.loads(LEDGER_JSON_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                disk_trades = raw
        except Exception:
            pass

    combined = _merge_trades_by_id(session_trades, disk_trades)
    if pull_remote or not combined:
        gh_trades = _fetch_ledger_from_github()
        if isinstance(gh_trades, list) and gh_trades:
            combined = _merge_trades_by_id(combined, gh_trades)

    st.session_state["profit_analyser_trades"] = combined
    return list(combined)


def _save_ledger_trades(trades: list[dict[str, Any]], commit_msg: str = "Update ledger") -> None:
    st.session_state["profit_analyser_trades"] = trades
    try:
        LEDGER_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
        LEDGER_JSON_PATH.write_text(json.dumps(trades, indent=2), encoding="utf-8")
    except Exception:
        pass
    if st.session_state.get("auto_sync_github_ledger", False):
        _sync_ledger_to_github(trades, commit_msg)


def _normalize_candidate(item: dict[str, Any], default_page: str) -> dict[str, Any] | None:
    page_id = canonical_page_name(str(item.get("page") or item.get("scanner") or item.get("module") or default_page))

    sym = str(
        item.get("symbol")
        or item.get("ticker")
        or item.get("scrip")
        or item.get("contract")
        or item.get("stock")
        or item.get("name")
        or ""
    ).strip()
    if not sym:
        return None

    ltp = _safe_float(item.get("ltp") or item.get("price") or item.get("last_price") or item.get("close"))
    entry = _safe_float(
        item.get("entry")
        or item.get("entry_price")
        or item.get("buy_price")
        or item.get("trigger")
    )
    if entry <= 0 and ltp > 0:
        entry = ltp

    sl = _safe_float(
        item.get("sl")
        or item.get("stop_loss")
        or item.get("stoploss")
    )
    t1 = _safe_float(
        item.get("t1")
        or item.get("target_1")
        or item.get("target1")
        or item.get("target")
    )
    t2 = _safe_float(
        item.get("t2")
        or item.get("target_2")
        or item.get("target2")
    )

    side = str(item.get("side") or item.get("direction") or item.get("action") or "BUY").upper()
    opt_type = str(item.get("opt_type") or item.get("option_type") or item.get("type") or "").upper()
    if opt_type not in ("CE", "PE"):
        if sym.endswith("CE") or " CE" in sym:
            opt_type = "CE"
        elif sym.endswith("PE") or " PE" in sym:
            opt_type = "PE"
        else:
            opt_type = ""

    is_bearish = (
        page_id == "06_Bearish"
        or ("SELL" in side)
        or ("SHORT" in side)
        or ("BEAR" in side)
        or (opt_type == "PE" and "BUY" not in side)
    )

    if entry > 0:
        if sl <= 0:
            sl = round(entry * (1.03 if not opt_type else 1.20) if is_bearish else entry * (0.97 if not opt_type else 0.80), 2)
        if t1 <= 0:
            t1 = round(entry * (0.96 if not opt_type else 0.75) if is_bearish else entry * (1.04 if not opt_type else 1.25), 2)
        if t2 <= 0:
            t2 = round(entry * (0.92 if not opt_type else 0.55) if is_bearish else entry * (1.08 if not opt_type else 1.50), 2)

    qty = max(_safe_int(item.get("qty") or item.get("quantity"), LOT_SIZE), 1)
    verdict = str(item.get("verdict") or item.get("signal") or item.get("status") or "ACTIVE").strip()
    category = str(item.get("category") or item.get("segment") or ("OPTIONS" if opt_type else "EQUITY")).strip()

    return {
        "page": page_id,
        "category": category,
        "symbol": sym,
        "side": "SELL" if is_bearish and opt_type == "" else "BUY",
        "opt_type": opt_type,
        "strike": str(item.get("strike") or ""),
        "qty": qty,
        "ltp": round(ltp, 2),
        "change_pct": round(_safe_float(item.get("change_pct") or item.get("pct_change") or item.get("change")), 2),
        "pcr": item.get("pcr"),
        "max_pain": item.get("max_pain"),
        "entry": round(entry, 2),
        "sl": round(sl, 2),
        "t1": round(t1, 2),
        "t2": round(t2, 2),
        "verdict": verdict,
        "notes": str(item.get("notes") or item.get("reason") or f"Pulled from {page_id}"),
    }


def publish_page_picks(page_name: str, data: Any) -> None:
    """
    Publishes stocks/setups strictly for `page_name` into live_scanner_picks[page_id]
    and records them into tracker + ledger.
    """
    page_id = canonical_page_name(page_name)
    records: list[dict[str, Any]] = []

    if isinstance(data, pd.DataFrame) and not data.empty:
        for _, row in data.iterrows():
            rec = row.to_dict()
            rec["page"] = page_id
            records.append(rec)
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                rec = dict(item)
                rec["page"] = page_id
                records.append(rec)

    lsp = st.session_state.get("live_scanner_picks")
    if not isinstance(lsp, dict):
        lsp = {}
    if records:
        lsp[page_id] = records
    st.session_state["live_scanner_picks"] = lsp

    end_of_page_auto_record(page_id)


def _collect_page_candidates(page_name: str) -> list[dict[str, Any]]:
    """
    Strictly collects candidates belonging to `page_id` so each page's pulled
    stocks are attributed cleanly to that specific page.
    """
    page_id = canonical_page_name(page_name)
    if page_id == "App_And_Profit_Analyser":
        return []

    candidates: list[dict[str, Any]] = []

    lsp = st.session_state.get("live_scanner_picks")
    if isinstance(lsp, dict):
        for src_page, items in lsp.items():
            resolved_src = canonical_page_name(str(src_page or ""))
            if resolved_src != page_id or not isinstance(items, list):
                continue
            for it in items:
                if isinstance(it, dict):
                    norm = _normalize_candidate(it, page_id)
                    if norm and norm["page"] == page_id:
                        candidates.append(norm)

    for key in PAGE_SESSION_KEYS.get(page_id, ()):
        val = st.session_state.get(key)
        if isinstance(val, list):
            for it in val:
                if isinstance(it, dict):
                    norm = _normalize_candidate(it, page_id)
                    if norm and norm["page"] == page_id:
                        candidates.append(norm)
        elif isinstance(val, pd.DataFrame) and not val.empty:
            for _, row in val.head(25).iterrows():
                norm = _normalize_candidate(row.to_dict(), page_id)
                if norm and norm["page"] == page_id:
                    candidates.append(norm)

    deduped: dict[tuple[str, str], dict[str, Any]] = {}
    for c in candidates:
        deduped[(c["page"], c["symbol"])] = c
    return list(deduped.values())


def fetch_latest_prices_for_trades(
    trades: list[dict[str, Any]],
    tracker_df: pd.DataFrame,
) -> dict[str, float]:
    """
    Auto-fetches latest prices from market_tracker_df and yfinance (for equity/index symbols).
    """
    price_map: dict[str, float] = {}

    if not tracker_df.empty and "symbol" in tracker_df.columns:
        sorted_trk = tracker_df.sort_values("recorded_at_ist", ascending=True)
        for _, r in sorted_trk.iterrows():
            sym = str(r.get("symbol") or "").strip()
            px = _safe_float(r.get("ltp"))
            if px <= 0:
                px = _safe_float(r.get("entry"))
            if sym and px > 0:
                price_map[sym] = round(px, 2)

    yf_candidates: list[str] = []
    for t in trades:
        sym = str(t.get("symbol") or "").strip()
        if not sym or sym.endswith(("CE", "PE")):
            continue
        ticker = sym if (sym.endswith((".NS", ".BO")) or sym.startswith("^")) else f"{sym}.NS"
        if ticker not in yf_candidates:
            yf_candidates.append(ticker)

    if yf_candidates:
        try:
            import yfinance as yf  # type: ignore

            for tk in yf_candidates[:30]:
                try:
                    hist = yf.Ticker(tk).history(period="1d", interval="5m")
                    if hist is not None and not hist.empty and "Close" in hist.columns:
                        last_close = _safe_float(hist["Close"].dropna().iloc[-1])
                        if last_close > 0:
                            base_sym = tk[:-3] if tk.endswith((".NS", ".BO")) else tk
                            price_map[tk] = round(last_close, 2)
                            price_map[base_sym] = round(last_close, 2)
                except Exception:
                    continue
        except Exception:
            pass

    return price_map


def evaluate_target_progress(
    trades: list[dict[str, Any]],
    tracker_df: pd.DataFrame,
    auto_close_on_target_or_sl: bool = True,
    fetched_prices: dict[str, float] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """
    Refined T1 vs T2 vs SL evaluator:
    - Checks T1 and T2 independently so T2 hits are never suppressed when T1 was already hit.
    - Tracks peak favorable price (max_seen_px / min_seen_px) and checks SL accurately.
    """
    if not trades:
        return trades, False

    latest_px_by_sym: dict[str, float] = {}
    if not tracker_df.empty and "symbol" in tracker_df.columns:
        sorted_trk = tracker_df.sort_values("recorded_at_ist", ascending=True)
        for _, r in sorted_trk.iterrows():
            sym = str(r.get("symbol") or "").strip()
            px = _safe_float(r.get("ltp"))
            if px <= 0:
                px = _safe_float(r.get("entry"))
            if sym and px > 0:
                latest_px_by_sym[sym] = px

    if fetched_prices:
        for k, v in fetched_prices.items():
            px = _safe_float(v)
            if k and px > 0:
                latest_px_by_sym[str(k).strip()] = px

    changed = False
    for t in trades:
        if not isinstance(t, dict):
            continue

        if "source_page" in t:
            canon_sp = canonical_page_name(str(t["source_page"]))
            if canon_sp != t["source_page"]:
                t["source_page"] = canon_sp
                changed = True

        sym = str(t.get("symbol") or "").strip()
        entry = _safe_float(t.get("entry"))
        sl = _safe_float(t.get("sl"))
        t1 = _safe_float(t.get("t1"))
        t2 = _safe_float(t.get("t2"))
        side = str(t.get("side") or "BUY").upper()
        is_short = "SELL" in side or "SHORT" in side

        obs_px = _safe_float(t.get("last_observed_px"))
        for key_try in (sym, f"{sym}.NS", f"{sym}.BO"):
            if key_try in latest_px_by_sym and latest_px_by_sym[key_try] > 0:
                obs_px = latest_px_by_sym[key_try]
                break

        if obs_px > 0 and _safe_float(t.get("last_observed_px")) != obs_px:
            t["last_observed_px"] = obs_px
            changed = True

        if obs_px > 0:
            prev_max = _safe_float(t.get("max_seen_px"), obs_px)
            prev_min = _safe_float(t.get("min_seen_px"), obs_px)
            new_max = max(prev_max, obs_px)
            new_min = min(prev_min, obs_px) if prev_min > 0 else obs_px
            if new_max != _safe_float(t.get("max_seen_px")):
                t["max_seen_px"] = new_max
                changed = True
            if new_min != _safe_float(t.get("min_seen_px")):
                t["min_seen_px"] = new_min
                changed = True

        t1_reached = bool(t.get("t1_hit", False))
        t2_reached = bool(t.get("t2_hit", False))
        sl_reached = bool(t.get("sl_hit", False))

        favorable_px = (
            max(obs_px, _safe_float(t.get("max_seen_px")))
            if not is_short
            else min(obs_px or 1e18, _safe_float(t.get("min_seen_px")) or 1e18)
        )
        adverse_px = (
            min(obs_px or 1e18, _safe_float(t.get("min_seen_px")) or 1e18)
            if not is_short
            else max(obs_px, _safe_float(t.get("max_seen_px")))
        )

        if entry > 0 and favorable_px > 0:
            if not is_short:
                if t1 > 0 and favorable_px >= t1:
                    t1_reached = True
                if t2 > 0 and favorable_px >= t2:
                    t1_reached = True
                    t2_reached = True
            else:
                if t1 > 0 and favorable_px <= t1:
                    t1_reached = True
                if t2 > 0 and favorable_px <= t2:
                    t1_reached = True
                    t2_reached = True

        if entry > 0 and sl > 0 and adverse_px > 0 and not t2_reached:
            if not is_short and adverse_px <= sl and not t1_reached:
                sl_reached = True
            elif is_short and adverse_px >= sl and not t1_reached:
                sl_reached = True

        if t1_reached != bool(t.get("t1_hit", False)):
            t["t1_hit"] = t1_reached
            changed = True
        if t2_reached != bool(t.get("t2_hit", False)):
            t["t2_hit"] = t2_reached
            changed = True
        if sl_reached != bool(t.get("sl_hit", False)):
            t["sl_hit"] = sl_reached
            changed = True

        if t2_reached:
            proj_state = "T2_TARGET_HIT"
        elif t1_reached:
            proj_state = "T1_TARGET_HIT"
        elif sl_reached:
            proj_state = "SL_BREACHED"
        else:
            proj_state = "PENDING_TARGET"

        if t.get("target_status") != proj_state:
            t["target_status"] = proj_state
            changed = True

        cur_status = str(t.get("status", "OPEN")).upper()
        if auto_close_on_target_or_sl and cur_status in ("OPEN", "AUTO_TRACKED", "T1_HIT"):
            if t2_reached and t2 > 0 and cur_status != "T2_HIT":
                t["status"] = "T2_HIT"
                t["exit_price"] = t2
                changed = True
            elif t1_reached and t1 > 0 and cur_status in ("OPEN", "AUTO_TRACKED"):
                t["status"] = "T1_HIT"
                t["exit_price"] = t1
                changed = True
            elif sl_reached and sl > 0 and cur_status in ("OPEN", "AUTO_TRACKED"):
                t["status"] = "SL_HIT"
                t["exit_price"] = sl
                changed = True

    return trades, changed


def end_of_page_auto_record(page_name: str) -> None:
    """
    Records page visits and pulled setups strictly for `page_name` continuously
    without lockouts, preserving every distinct minute/time popup.
    """
    page_id = canonical_page_name(page_name)
    now_ist = _now_ist()
    ts_ist = now_ist.strftime("%Y-%m-%d %H:%M:%S")
    bucket_ist = now_ist.strftime("%Y-%m-%d %H:%M")
    time_bucket_tag = now_ist.strftime("%Y%m%d_%H%M")
    market_open = _is_market_open_ist(now_ist)

    auto_record_enabled = bool(st.session_state.get("auto_record_all_pages", True))
    auto_promote_ledger = bool(st.session_state.get("auto_promote_to_ledger", True))
    only_market_hours = bool(st.session_state.get("record_only_market_hours", False))

    if not auto_record_enabled or (only_market_hours and not market_open):
        return

    tracker_df = _load_tracker_df()
    existing_keys = set(
        tracker_df["bucket_ist"].astype(str)
        + "|"
        + tracker_df["page"].astype(str)
        + "|"
        + tracker_df["symbol"].astype(str)
    )

    new_tracker_rows: list[dict[str, Any]] = []
    candidates = _collect_page_candidates(page_id)

    if candidates:
        for cand in candidates:
            target_page = canonical_page_name(cand["page"] or page_id)
            key = f"{bucket_ist}|{target_page}|{cand['symbol']}"
            if key not in existing_keys:
                existing_keys.add(key)
                new_tracker_rows.append({
                    "recorded_at_ist": ts_ist,
                    "bucket_ist": bucket_ist,
                    "page": target_page,
                    "category": cand["category"],
                    "symbol": cand["symbol"],
                    "ltp": cand["ltp"],
                    "change_pct": cand["change_pct"],
                    "pcr": cand["pcr"],
                    "max_pain": cand["max_pain"],
                    "verdict": cand["verdict"],
                    "strike": cand["strike"],
                    "opt_type": cand["opt_type"],
                    "entry": cand["entry"],
                    "sl": cand["sl"],
                    "t1": cand["t1"],
                    "t2": cand["t2"],
                    "trigger_status": "MARKET_OPEN" if market_open else "OFF_MARKET",
                })
    elif page_id != "App_And_Profit_Analyser":
        visit_sym = f"{page_id}_VISIT"
        key = f"{bucket_ist}|{page_id}|{visit_sym}"
        if key not in existing_keys:
            existing_keys.add(key)
            new_tracker_rows.append({
                "recorded_at_ist": ts_ist,
                "bucket_ist": bucket_ist,
                "page": page_id,
                "category": "PAGE_AUDIT",
                "symbol": visit_sym,
                "ltp": 0.0,
                "change_pct": 0.0,
                "pcr": None,
                "max_pain": None,
                "verdict": "OPEN_LIVE" if market_open else "OPEN_OFF_HOURS",
                "strike": "",
                "opt_type": "",
                "entry": 0.0,
                "sl": 0.0,
                "t1": 0.0,
                "t2": 0.0,
                "trigger_status": "MARKET_OPEN" if market_open else "OFF_MARKET",
            })

    if new_tracker_rows:
        tracker_df = pd.concat([tracker_df, pd.DataFrame(new_tracker_rows)], ignore_index=True)
        _save_tracker_df(tracker_df)

    if auto_promote_ledger and candidates:
        trades = _load_ledger_trades()
        existing_ids = {str(t.get("trade_id", "")) for t in trades}
        added_any = False

        for cand in candidates:
            if cand["entry"] <= 0:
                continue
            src_page = canonical_page_name(cand["page"] or page_id)
            trade_id = f"TRK_{time_bucket_tag}_{src_page}_{cand['symbol']}"
            if trade_id in existing_ids:
                continue

            trades.append({
                "trade_id": trade_id,
                "recorded_at_ist": ts_ist,
                "bucket_ist": bucket_ist,
                "source_page": src_page,
                "symbol": cand["symbol"],
                "side": cand["side"],
                "qty": cand["qty"],
                "entry": cand["entry"],
                "sl": cand["sl"],
                "t1": cand["t1"],
                "t2": cand["t2"],
                "last_observed_px": cand["ltp"] or cand["entry"],
                "max_seen_px": max(cand["ltp"], cand["entry"]),
                "min_seen_px": min(cand["ltp"] or cand["entry"], cand["entry"]),
                "t1_hit": False,
                "t2_hit": False,
                "sl_hit": False,
                "target_status": "PENDING_TARGET",
                "status": "AUTO_TRACKED",
                "exit_price": None,
                "notes": cand["notes"],
            })
            existing_ids.add(trade_id)
            added_any = True

        if added_any:
            _save_ledger_trades(trades, f"Auto-record setups from {page_id} ({bucket_ist})")
