from __future__ import annotations

import base64
from datetime import datetime, time as dt_time
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st

from utils.auto_end_recorder import end_of_page_auto_record, evaluate_target_progress

st.set_page_config(
    page_title="App, Risk Guardrail & Profit Analyser",
    layout="wide",
)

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


def _now_ist() -> datetime:
    return datetime.now(IST_ZONE)


def _is_market_open_ist(dt_ist: datetime) -> bool:
    return dt_ist.weekday() < 5 and dt_time(9, 15) <= dt_ist.time() <= dt_time(15, 30)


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
        res = requests.get(url, headers=headers, params={"ref": branch}, timeout=10)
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
        get_res = requests.get(url, headers=headers, params={"ref": branch}, timeout=10)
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

        put_res = requests.put(url, headers=headers, json=payload, timeout=15)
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
    return df[TRACKER_COLUMNS]


def _merge_trades_by_id(primary: list[dict[str, Any]], secondary: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    for idx, t in enumerate(secondary):
        if not isinstance(t, dict):
            continue
        tid = str(t.get("trade_id") or f"ROW_{idx}_{t.get('recorded_at_ist', '')}_{t.get('symbol', '')}")
        if tid not in merged:
            order.append(tid)
        merged[tid] = dict(t)

    for idx, t in enumerate(primary):
        if not isinstance(t, dict):
            continue
        tid = str(t.get("trade_id") or f"ROW_{idx}_{t.get('recorded_at_ist', '')}_{t.get('symbol', '')}")
        if tid not in merged:
            order.append(tid)
        merged[tid] = dict(t)

    return [merged[k] for k in order]


def _load_initial_trades(pull_remote: bool = False) -> list[dict[str, Any]]:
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


def _save_trades_ledger(
    trades: list[dict[str, Any]],
    sync_github: bool = False,
    commit_msg: str = "Update profit analyser ledger",
) -> bool:
    st.session_state["profit_analyser_trades"] = trades
    try:
        LEDGER_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
        LEDGER_JSON_PATH.write_text(json.dumps(trades, indent=2), encoding="utf-8")
    except Exception:
        pass
    if sync_github:
        return _sync_ledger_to_github(trades, commit_msg)
    return False


def _parse_trade_ist_dt(trade: dict[str, Any]) -> pd.Timestamp:
    for field in ("recorded_at_ist", "bucket_ist", "date", "timestamp"):
        val = trade.get(field)
        if val is not None and str(val).strip() != "":
            ts = pd.to_datetime(str(val).strip(), errors="coerce")
            if pd.notna(ts):
                if ts.tzinfo is None:
                    return ts.tz_localize(IST_ZONE)
                return ts.tz_convert(IST_ZONE)
    return pd.NaT


def _compute_trade_pnl_rs(trade: dict[str, Any]) -> float:
    status = str(trade.get("status", "OPEN")).upper()
    qty = max(int(trade.get("qty", LOT_SIZE) or LOT_SIZE), 1)
    entry = float(trade.get("entry", 0.0) or 0.0)
    sl = float(trade.get("sl", entry * 0.80) or entry * 0.80)
    t1 = float(trade.get("t1", entry * 1.30) or entry * 1.30)
    t2 = float(trade.get("t2", entry * 1.65) or entry * 1.65)
    exit_px = trade.get("exit_price")

    if status in ("OPEN", "AUTO_TRACKED", "SKIPPED"):
        return 0.0
    if exit_px is not None and str(exit_px).strip() != "":
        try:
            exit_num = float(exit_px)
            if exit_num > 0:
                return round((exit_num - entry) * qty, 2)
        except ValueError:
            pass
    if status == "SL_HIT":
        return round((sl - entry) * qty, 2)
    if status == "T1_HIT":
        return round((t1 - entry) * qty, 2)
    if status == "T2_HIT":
        return round((t2 - entry) * qty, 2)
    if status == "TIME_EXIT":
        return round((entry * 1.05 - entry) * qty, 2)
    return 0.0


def _compute_projected_pnl_rs(trade: dict[str, Any]) -> float:
    """Projects PnL toward T1 if entry & t1 exist, or realized PnL if already closed."""
    status = str(trade.get("status", "OPEN")).upper()
    if status in ("T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT"):
        return _compute_trade_pnl_rs(trade)
    if status == "SKIPPED":
        return 0.0
    qty = max(int(trade.get("qty", LOT_SIZE) or LOT_SIZE), 1)
    entry = float(trade.get("entry", 0.0) or 0.0)
    t1 = float(trade.get("t1", 0.0) or 0.0)
    if entry > 0 and t1 > 0:
        return round((t1 - entry) * qty, 2)
    return 0.0


def _compute_open_sl_risk_rs(trade: dict[str, Any]) -> float:
    status = str(trade.get("status", "OPEN")).upper()
    if status not in ("OPEN", "AUTO_TRACKED"):
        return 0.0
    qty = max(int(trade.get("qty", LOT_SIZE) or LOT_SIZE), 1)
    entry = float(trade.get("entry", 0.0) or 0.0)
    sl = float(trade.get("sl", entry * 0.80) or entry * 0.80)
    return round(max(0.0, (entry - sl) * qty), 2)


def _flatten_live_scanner_picks() -> list[dict[str, Any]]:
    picks_map = st.session_state.get("live_scanner_picks", {})
    if not isinstance(picks_map, dict):
        return []
    flattened: list[dict[str, Any]] = []
    for source_name, items in picks_map.items():
        if not isinstance(items, list):
            continue
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            flattened.append({
                "pick_id": f"{source_name}_{item.get('symbol', 'NA')}_{idx}",
                "scanner": str(source_name),
                "symbol": str(item.get("symbol", "NIFTY")),
                "side": str(item.get("side", "BUY")),
                "qty": int(item.get("qty", LOT_SIZE) or LOT_SIZE),
                "entry": float(item.get("entry", 0.0) or 0.0),
                "sl": float(item.get("sl", 0.0) or 0.0),
                "t1": float(item.get("t1", 0.0) or 0.0),
                "t2": float(item.get("t2", 0.0) or 0.0),
                "expiry": str(item.get("expiry", "")),
                "notes": str(item.get("notes", "")),
            })
    return flattened


def _build_ledger_history_df(trades: list[dict[str, Any]]) -> pd.DataFrame:
    if not trades:
        return pd.DataFrame()
    rows: list[dict[str, Any]] = []
    for idx, t in enumerate(trades):
        dt_ist = _parse_trade_ist_dt(t)
        pnl_rs = _compute_trade_pnl_rs(t)
        proj_pnl_rs = _compute_projected_pnl_rs(t)
        sl_risk_rs = _compute_open_sl_risk_rs(t)
        status_u = str(t.get("status", "OPEN")).upper()
        is_closed = status_u in ("T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT")

        if pd.notna(dt_ist):
            iso_cal = dt_ist.isocalendar()
            date_str = dt_ist.strftime("%Y-%m-%d")
            week_str = f"{iso_cal.year}-W{int(iso_cal.week):02d}"
            month_str = dt_ist.strftime("%Y-%m")
            year_str = dt_ist.strftime("%Y")
            ts_str = dt_ist.strftime("%Y-%m-%d %H:%M:%S")
        else:
            date_str = "Unknown"
            week_str = "Unknown"
            month_str = "Unknown"
            year_str = "Unknown"
            ts_str = str(t.get("recorded_at_ist", ""))

        rows.append({
            "#": idx,
            "trade_id": str(t.get("trade_id", "")),
            "Time (IST)": ts_str,
            "Date": date_str,
            "Week": week_str,
            "Month": month_str,
            "Year": year_str,
            "Page": str(t.get("source_page") or t.get("page") or "Unknown"),
            "Symbol": str(t.get("symbol", "")),
            "Side": str(t.get("side", "BUY")),
            "Qty": int(t.get("qty", LOT_SIZE) or LOT_SIZE),
            "Entry": float(t.get("entry", 0.0) or 0.0),
            "SL": float(t.get("sl", 0.0) or 0.0),
            "T1": float(t.get("t1", 0.0) or 0.0),
            "T2": float(t.get("t2", 0.0) or 0.0),
            "Target State": str(t.get("target_status") or ("T1_TARGET_HIT" if t.get("t1_hit") else "PENDING_TARGET")),
            "Status": status_u,
            "Is_Closed": is_closed,
            "Is_Win": is_closed and pnl_rs > 0,
            "Is_Loss": is_closed and pnl_rs < 0,
            "Exit Px": t.get("exit_price"),
            "PnL (₹)": pnl_rs,
            "Proj T1 PnL (₹)": proj_pnl_rs,
            "Open SL Risk (₹)": sl_risk_rs,
            "Notes": str(t.get("notes", "")),
        })
    return pd.DataFrame(rows)


def _summarize_period(df: pd.DataFrame, group_col: str) -> pd.DataFrame:
    if df.empty or group_col not in df.columns:
        return pd.DataFrame()
    records: list[dict[str, Any]] = []
    for key, grp in df.groupby(group_col, dropna=False):
        closed_grp = grp[grp["Is_Closed"]]
        realized = round(float(closed_grp["PnL (₹)"].sum()), 2) if not closed_grp.empty else 0.0
        proj_t1 = round(float(grp["Proj T1 PnL (₹)"].sum()), 2)
        wins_cnt = int(closed_grp["Is_Win"].sum()) if not closed_grp.empty else 0
        losses_cnt = int(closed_grp["Is_Loss"].sum()) if not closed_grp.empty else 0
        closed_cnt = len(closed_grp)
        win_rate = round((wins_cnt / closed_cnt) * 100.0, 1) if closed_cnt > 0 else 0.0
        t1_hit_cnt = int(grp["Target State"].astype(str).str.contains("T1_TARGET_HIT|T2_TARGET_HIT", regex=True).sum())
        t1_hit_rate = round((t1_hit_cnt / len(grp)) * 100.0, 1) if len(grp) > 0 else 0.0
        open_risk = round(float(grp["Open SL Risk (₹)"].sum()), 2)
        records.append({
            group_col: str(key),
            "Total Setups": int(len(grp)),
            "T1/T2 Hit %": t1_hit_rate,
            "Closed": closed_cnt,
            "W / L": f"{wins_cnt}W / {losses_cnt}L",
            "Win Rate %": win_rate,
            "Closed PnL (₹)": realized,
            "Proj T1 PnL (₹)": proj_t1,
            "Open SL Risk (₹)": open_risk,
        })
    out = pd.DataFrame(records)
    return out.sort_values(group_col, ascending=False).reset_index(drop=True)


# ---------------------------------------------------------
# HEADER & TOP BAR
# ---------------------------------------------------------
now_ist = _now_ist()
today_ist_str = now_ist.strftime("%Y-%m-%d")
market_open = _is_market_open_ist(now_ist)
gh_token_present, gh_repo, gh_branch, gh_ledger_path = _gh_config()

h1, h2 = st.columns([3, 1.35])
with h1:
    st.title("🛡️ App, Risk Guardrail & Profit Analyser")
    st.markdown(
        "Centralized control tower connected to **`market_tracker_log.csv`**, **`live_scanner_picks`**, "
        "and **`profit_analyser_trades`**—auto-recording across **all pages**, tracking **T1/T2 target hit accuracy**, "
        "enforcing your **daily max-loss cap**, and rolling up across **dates, weeks, months & years**."
    )

with h2:
    st.markdown("<br>", unsafe_allow_html=True)
    b1, b2, b3 = st.columns([1.15, 1.15, 1.0])
    pull_gh_clicked = False
    with b1:
        if st.button("🔄 Sync Feeds", type="primary", use_container_width=True):
            st.cache_data.clear()
            st.rerun()
    with b2:
        if st.button("☁️ Pull GH", use_container_width=True, help="Fetch latest ledger from GitHub repo"):
            pull_gh_clicked = True
    with b3:
        sync_gh_toggle = st.toggle(
            "GH Sync",
            value=bool(st.session_state.get("auto_sync_github_ledger", bool(gh_token_present))),
            help="Push ledger updates to GitHub",
        )
        st.session_state["auto_sync_github_ledger"] = sync_gh_toggle
    status_badge = "🟢 Market Open" if market_open else "🟡 Market Closed"
    gh_badge = "☁️ GH Token Ready" if gh_token_present else "💾 Local/Session Only"
    st.caption(f"{status_badge} • {gh_badge} • **{now_ist.strftime('%I:%M:%S %p IST')}**")

st.markdown("---")

# ---------------------------------------------------------
# 1. DAILY RISK GUARDRAIL & AUTO-RECORD SETTINGS
# ---------------------------------------------------------
st.markdown("### 🚨 Daily Risk Guardrail & All-Pages Auto-Record Configuration")
g1, g2, g3, g4 = st.columns([1.3, 1.2, 1.3, 1.5])

with g1:
    daily_max_loss_rs = st.number_input(
        "🛑 Daily Max Loss Cap (₹)",
        min_value=500.0,
        max_value=250000.0,
        value=float(st.session_state.get("daily_max_loss_rs", 5000.0)),
        step=500.0,
    )
    st.session_state["daily_max_loss_rs"] = daily_max_loss_rs

with g2:
    max_trades_per_day = st.number_input(
        "🔢 Max Trades / Day",
        min_value=1,
        max_value=50,
        value=int(st.session_state.get("max_trades_per_day", 4)),
        step=1,
    )
    st.session_state["max_trades_per_day"] = max_trades_per_day

with g3:
    default_lots = st.selectbox(
        f"📦 Default Trade Lots (1 Lot = {LOT_SIZE})",
        [1, 2, 4, 8],
        index=0,
    )
    default_qty = default_lots * LOT_SIZE

with g4:
    auto_all_pages = st.checkbox(
        "Auto-Record From All Pages",
        value=bool(st.session_state.get("auto_record_all_pages", True)),
    )
    st.session_state["auto_record_all_pages"] = auto_all_pages

    auto_promote = st.checkbox(
        "Auto-Promote Setups to Ledger",
        value=bool(st.session_state.get("auto_promote_to_ledger", True)),
    )
    st.session_state["auto_promote_to_ledger"] = auto_promote

    override_guardrail = st.checkbox(
        "Override Guardrail Lockout",
        value=False,
    )

trades = _load_initial_trades(pull_remote=pull_gh_clicked)
tracker_df = _load_tracker_df()
live_picks = _flatten_live_scanner_picks()
history_df = _build_ledger_history_df(trades)

today_trades = [
    t for t in trades
    if str(_parse_trade_ist_dt(t).strftime("%Y-%m-%d") if pd.notna(_parse_trade_ist_dt(t)) else t.get("recorded_at_ist", "")).startswith(today_ist_str)
    and str(t.get("status", "OPEN")).upper() != "SKIPPED"
]
today_realized_pnl = round(sum(_compute_trade_pnl_rs(t) for t in today_trades), 2)
today_open_sl_risk = round(sum(_compute_open_sl_risk_rs(t) for t in today_trades), 2)
today_loss_used = round(max(0.0, -today_realized_pnl) + today_open_sl_risk, 2)
remaining_loss_budget = round(max(0.0, daily_max_loss_rs - today_loss_used), 2)
today_trade_count = len(today_trades)

loss_breached = today_loss_used >= daily_max_loss_rs
count_breached = today_trade_count >= max_trades_per_day
guardrail_blocked = (loss_breached or count_breached) and (not override_guardrail)

if loss_breached or count_breached:
    reasons = []
    if loss_breached:
        reasons.append(f"Daily Loss/Risk Used ₹{today_loss_used:,.0f} reached Cap ₹{daily_max_loss_rs:,.0f}")
    if count_breached:
        reasons.append(f"Trade Count {today_trade_count} reached Max {max_trades_per_day}/day")
    if override_guardrail:
        st.warning(f"⚠️ **Guardrail Breached (Override Active):** {' • '.join(reasons)}.")
    else:
        st.error(f"🛑 **DAILY GUARDRAIL LOCKOUT:** {' • '.join(reasons)}. New trade additions are blocked.")
elif today_loss_used >= 0.75 * daily_max_loss_rs:
    st.warning(
        f"⚠️ **Approaching Daily Loss Cap:** Used ₹{today_loss_used:,.0f} of ₹{daily_max_loss_rs:,.0f} "
        f"(₹{remaining_loss_budget:,.0f} remaining)."
    )
else:
    st.success(
        f"✅ **Guardrail Healthy:** Loss/Risk Used ₹{today_loss_used:,.0f} / ₹{daily_max_loss_rs:,.0f} "
        f"(₹{remaining_loss_budget:,.0f} left) • Trades Today: {today_trade_count} / {max_trades_per_day}."
    )

# ---------------------------------------------------------
# 2. WIN/LOSS, PROJECTED ACCURACY & PnL ANALYTICS
# ---------------------------------------------------------
closed_trades = [
    t for t in trades
    if str(t.get("status", "")).upper() in ("T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT")
]
pnls = [_compute_trade_pnl_rs(t) for t in closed_trades]
wins = [p for p in pnls if p > 0]
losses = [p for p in pnls if p < 0]

total_closed_pnl = round(sum(pnls), 2)
total_proj_t1_pnl = round(sum(_compute_projected_pnl_rs(t) for t in trades if str(t.get("status", "")).upper() != "SKIPPED"), 2)
win_rate_pct = round((len(wins) / len(closed_trades)) * 100.0, 1) if closed_trades else 0.0
avg_win = round(sum(wins) / len(wins), 2) if wins else 0.0
avg_loss = round(sum(losses) / len(losses), 2) if losses else 0.0
gross_profit = sum(wins)
gross_loss = abs(sum(losses))
profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (float("inf") if gross_profit > 0 else 0.0)
expectancy_rs = round(total_closed_pnl / len(closed_trades), 2) if closed_trades else 0.0

k1, k2, k3, k4, k5, k6 = st.columns(6)
k1.metric("Closed PnL (All)", f"₹{total_closed_pnl:+,.0f}", f"Proj T1: ₹{total_proj_t1_pnl:+,.0f}")
k2.metric("Win Rate", f"{win_rate_pct:.1f}%", f"{len(wins)}W / {len(losses)}L ({len(closed_trades)} closed)")
k3.metric("Avg Win / Avg Loss", f"₹{avg_win:+,.0f}", f"Avg Loss: ₹{avg_loss:+,.0f}")
k4.metric("Profit Factor", f"{profit_factor:.2f}" if profit_factor != float("inf") else "∞", f"Expectancy: ₹{expectancy_rs:+,.0f}/tr")
k5.metric("Open SL Risk (Today)", f"₹{today_open_sl_risk:,.0f}", f"Budget Left: ₹{remaining_loss_budget:,.0f}")
k6.metric("Live Picks / Log Rows", f"{len(live_picks)} / {len(tracker_df)}", f"{len(trades)} ledger trades")

# ---------------------------------------------------------
# 2B. TARGET ACHIEVEMENT & PROFIT IMPROVEMENT TRACKER
# ---------------------------------------------------------
st.markdown("### 🎯 Projected Target Hit Accuracy (T1 / T2 vs SL)")

tc1, tc2, tc3 = st.columns([1.4, 1.4, 2.2])
with tc1:
    auto_close_targets = st.checkbox(
        "Auto-Close Ledger on T1/T2/SL Hit",
        value=bool(st.session_state.get("auto_close_on_target_or_sl", False)),
        key="chk_auto_close_targets",
    )
    st.session_state["auto_close_on_target_or_sl"] = auto_close_targets
with tc2:
    if st.button("🎯 Re-Evaluate Targets Now", use_container_width=True):
        trades, _ = evaluate_target_progress(
            trades, tracker_df, auto_close_on_target_or_sl=auto_close_targets
        )
        _save_trades_ledger(trades, sync_github=sync_gh_toggle, commit_msg="Re-evaluate target hits")
        st.rerun()
with tc3:
    if trades:
        sim_choices = {
            i: f"#{i} | {t.get('symbol')} (Ent ₹{t.get('entry')}, SL ₹{t.get('sl')}, T1 ₹{t.get('t1')}, T2 ₹{t.get('t2')})"
            for i, t in enumerate(trades)
        }
        sim_idx = st.selectbox(
            "Inspect / Check Price Against Target",
            options=list(sim_choices.keys()),
            format_func=lambda i: sim_choices[i],
            key="sim_sel",
        )
        sim_px = st.number_input(
            "Observed Price / LTP (₹)",
            min_value=0.0,
            max_value=50000.0,
            value=float(trades[sim_idx].get("last_observed_px") or trades[sim_idx].get("entry") or 0.0),
            step=0.25,
            key="sim_px",
        )
        if st.button("Apply Observed Price & Check T1/T2/SL", use_container_width=True):
            trades[sim_idx]["last_observed_px"] = float(sim_px)
            trades[sim_idx]["max_seen_px"] = max(float(trades[sim_idx].get("max_seen_px") or 0.0), float(sim_px))
            cur_min = float(trades[sim_idx].get("min_seen_px") or 0.0)
            trades[sim_idx]["min_seen_px"] = min(cur_min, float(sim_px)) if cur_min > 0 else float(sim_px)
            trades, _ = evaluate_target_progress(trades, tracker_df, auto_close_on_target_or_sl=auto_close_targets)
            _save_trades_ledger(trades, sync_github=sync_gh_toggle, commit_msg=f"Check target on #{sim_idx} @ {sim_px}")
            st.rerun()

if trades:
    eval_rows = []
    for idx, t in enumerate(trades):
        t1_h = bool(t.get("t1_hit", False))
        t2_h = bool(t.get("t2_hit", False))
        sl_h = bool(t.get("sl_hit", False))
        eval_rows.append({
            "#": idx,
            "Page": str(t.get("source_page") or t.get("page") or "Unknown"),
            "Symbol": str(t.get("symbol") or ""),
            "Entry": float(t.get("entry") or 0.0),
            "SL": float(t.get("sl") or 0.0),
            "T1": float(t.get("t1") or 0.0),
            "T2": float(t.get("t2") or 0.0),
            "Observed Px": float(t.get("last_observed_px") or 0.0),
            "T1 Hit": "✅ Yes" if t1_h else "⏳ No",
            "T2 Hit": "🏆 Yes" if t2_h else "⏳ No",
            "SL Hit": "🛑 Yes" if sl_h else "No",
            "Target State": str(t.get("target_status") or "PENDING_TARGET"),
        })
    eval_df = pd.DataFrame(eval_rows)
    total_tracked = max(len(eval_df), 1)
    t1_hits_cnt = sum(1 for r in eval_rows if r["T1 Hit"].startswith("✅"))
    t2_hits_cnt = sum(1 for r in eval_rows if r["T2 Hit"].startswith("🏆"))
    sl_hits_cnt = sum(1 for r in eval_rows if r["SL Hit"].startswith("🛑"))

    m_t1, m_t2, m_sl = st.columns(3)
    m_t1.metric("T1 Target Hit Rate", f"{(t1_hits_cnt / total_tracked) * 100:.1f}%", f"{t1_hits_cnt} / {len(eval_df)} setups")
    m_t2.metric("T2 Target Hit Rate", f"{(t2_hits_cnt / total_tracked) * 100:.1f}%", f"{t2_hits_cnt} / {len(eval_df)} setups")
    m_sl.metric("SL Breach Rate", f"{(sl_hits_cnt / total_tracked) * 100:.1f}%", f"{sl_hits_cnt} / {len(eval_df)} setups")

    st.dataframe(eval_df, use_container_width=True, hide_index=True)

    page_target_summary = []
    for pg, grp in eval_df.groupby("Page"):
        n = len(grp)
        w1 = sum(1 for v in grp["T1 Hit"] if str(v).startswith("✅"))
        w2 = sum(1 for v in grp["T2 Hit"] if str(v).startswith("🏆"))
        lsl = sum(1 for v in grp["SL Hit"] if str(v).startswith("🛑"))
        page_target_summary.append({
            "Page": pg,
            "Projected Setups": n,
            "T1 Hit %": round((w1 / n) * 100, 1) if n else 0.0,
            "T2 Hit %": round((w2 / n) * 100, 1) if n else 0.0,
            "SL Hit %": round((lsl / n) * 100, 1) if n else 0.0,
        })
    st.markdown("#### 🧭 Target Hit Rate by Page (Improvisation Scorecard)")
    st.dataframe(pd.DataFrame(page_target_summary), use_container_width=True, hide_index=True)

st.markdown("---")

# ---------------------------------------------------------
# 3. LIVE SCANNER PICKS & 5-MIN TRACKER INGESTION
# ---------------------------------------------------------
col_left, col_right = st.columns([1.25, 1.25])

with col_left:
    st.markdown("### ⚡ Active `live_scanner_picks`")
    if not live_picks:
        st.info("No active picks in `live_scanner_picks` yet. Open any scanner page (`Index Options Alpha Sniper`, `Index`, `Intraday app`, `CNBC Top20 Momentum Scanner`, etc.) to populate picks.")
    else:
        picks_df = pd.DataFrame(live_picks)[
            ["scanner", "symbol", "side", "qty", "entry", "sl", "t1", "t2", "notes"]
        ]
        st.dataframe(picks_df, use_container_width=True, hide_index=True)

        pick_labels = [f"{p['scanner']} — {p['symbol']} @ ₹{p['entry']:.2f}" for p in live_picks]
        chosen_pick_idx = st.selectbox(
            "Select a scanner pick to log into Profit Analyser",
            options=list(range(len(live_picks))),
            format_func=lambda i: pick_labels[i],
        )
        chosen_pick = live_picks[chosen_pick_idx]
        pick_qty = int(chosen_pick.get("qty") or default_qty)
        pick_sl_risk = round(max(0.0, (chosen_pick["entry"] - chosen_pick["sl"]) * pick_qty), 2)

        if st.button(
            f"➕ Add Pick to Ledger (SL Risk ₹{pick_sl_risk:,.0f})",
            type="primary",
            disabled=guardrail_blocked,
            use_container_width=True,
        ):
            new_trade = {
                "trade_id": f"PA_{_now_ist().strftime('%Y%m%d_%H%M%S')}_{chosen_pick['symbol']}",
                "recorded_at_ist": _now_ist().strftime("%Y-%m-%d %H:%M:%S"),
                "bucket_ist": _now_ist().strftime("%Y-%m-%d %H:%M"),
                "source_page": chosen_pick["scanner"],
                "symbol": chosen_pick["symbol"],
                "side": chosen_pick["side"],
                "qty": pick_qty,
                "entry": float(chosen_pick["entry"]),
                "sl": float(chosen_pick["sl"]),
                "t1": float(chosen_pick["t1"]),
                "t2": float(chosen_pick["t2"]),
                "last_observed_px": float(chosen_pick["entry"]),
                "max_seen_px": float(chosen_pick["entry"]),
                "min_seen_px": float(chosen_pick["entry"]),
                "t1_hit": False,
                "t2_hit": False,
                "sl_hit": False,
                "target_status": "PENDING_TARGET",
                "status": "OPEN",
                "exit_price": None,
                "notes": chosen_pick["notes"],
            }
            trades.append(new_trade)
            _save_trades_ledger(trades, sync_github=sync_gh_toggle, commit_msg=f"Add trade {chosen_pick['symbol']}")
            st.success(f"Added `{chosen_pick['symbol']}` to Profit Analyser ledger.")
            st.rerun()

with col_right:
    st.markdown("### 📡 Recent `market_tracker_log.csv` Snapshots")
    if tracker_df.empty:
        st.info("No tracker rows found yet in `data/market_tracker_log.csv` or session state.")
    else:
        recent_t = tracker_df.sort_values("recorded_at_ist", ascending=False).head(15)
        st.dataframe(
            recent_t[["recorded_at_ist", "page", "symbol", "ltp", "pcr", "entry", "sl", "t1", "verdict"]],
            use_container_width=True,
            hide_index=True,
        )

        valid_rows = recent_t[recent_t["entry"].fillna(0) > 0]
        if not valid_rows.empty:
            top_row = valid_rows.iloc[0]
            existing_ids = {t.get("trade_id") for t in trades}
            import_id = f"TRK_{top_row['page']}_{top_row['bucket_ist']}_{top_row['symbol']}"
            if st.button(
                f"📥 Import Latest Snapshot ({top_row['symbol']} @ {top_row['bucket_ist']})",
                disabled=guardrail_blocked or (import_id in existing_ids),
                use_container_width=True,
            ):
                imported = {
                    "trade_id": import_id,
                    "recorded_at_ist": str(top_row["recorded_at_ist"]),
                    "bucket_ist": str(top_row["bucket_ist"]),
                    "source_page": str(top_row["page"]),
                    "symbol": str(top_row["symbol"]),
                    "side": "BUY",
                    "qty": int(default_qty),
                    "entry": float(top_row["entry"]),
                    "sl": float(top_row["sl"]),
                    "t1": float(top_row["t1"]),
                    "t2": float(top_row["t2"]),
                    "last_observed_px": float(top_row["ltp"] or top_row["entry"]),
                    "max_seen_px": max(float(top_row["ltp"] or 0.0), float(top_row["entry"])),
                    "min_seen_px": float(top_row["entry"]),
                    "t1_hit": False,
                    "t2_hit": False,
                    "sl_hit": False,
                    "target_status": "PENDING_TARGET",
                    "status": "OPEN",
                    "exit_price": None,
                    "notes": f"Imported from tracker ({top_row['verdict']})",
                }
                trades.append(imported)
                _save_trades_ledger(trades, sync_github=sync_gh_toggle, commit_msg=f"Import tracker row {top_row['symbol']}")
                st.success(f"Imported `{top_row['symbol']}` into trade ledger.")
                st.rerun()

st.markdown("---")

# ---------------------------------------------------------
# 4. MANUAL / CUSTOM TRADE ENTRY & WIN/LOSS OUTCOME UPDATER
# ---------------------------------------------------------
st.markdown("### 📝 Trade Ledger & Win/Loss Outcome Tracker")

with st.expander("➕ Log Custom Trade Manually", expanded=False):
    m1, m2, m3, m4, m5, m6 = st.columns([1.5, 1, 1, 1, 1, 1])
    with m1:
        m_sym = st.text_input("Symbol", value="NIFTY_ATM_CE")
    with m2:
        m_lots = st.number_input("Lots", min_value=1, max_value=50, value=default_lots, step=1)
    with m3:
        m_entry = st.number_input("Entry (₹)", min_value=0.05, max_value=5000.0, value=120.0, step=0.5)
    with m4:
        m_sl = st.number_input("Stop-Loss (₹)", min_value=0.05, max_value=5000.0, value=96.0, step=0.5)
    with m5:
        m_t1 = st.number_input("Target 1 (₹)", min_value=0.05, max_value=5000.0, value=156.0, step=0.5)
    with m6:
        m_t2 = st.number_input("Target 2 (₹)", min_value=0.05, max_value=5000.0, value=198.0, step=0.5)

    m_qty = int(m_lots) * LOT_SIZE
    m_sl_risk = round(max(0.0, (m_entry - m_sl) * m_qty), 2)
    if st.button(
        f"Save Manual Trade (SL Risk ₹{m_sl_risk:,.0f})",
        disabled=guardrail_blocked,
    ):
        trades.append({
            "trade_id": f"MAN_{_now_ist().strftime('%Y%m%d_%H%M%S')}_{m_sym}",
            "recorded_at_ist": _now_ist().strftime("%Y-%m-%d %H:%M:%S"),
            "bucket_ist": _now_ist().strftime("%Y-%m-%d %H:%M"),
            "source_page": "App_And_Profit_Analyser",
            "symbol": m_sym.strip(),
            "side": "BUY",
            "qty": m_qty,
            "entry": float(m_entry),
            "sl": float(m_sl),
            "t1": float(m_t1),
            "t2": float(m_t2),
            "last_observed_px": float(m_entry),
            "max_seen_px": float(m_entry),
            "min_seen_px": float(m_entry),
            "t1_hit": False,
            "t2_hit": False,
            "sl_hit": False,
            "target_status": "PENDING_TARGET",
            "status": "OPEN",
            "exit_price": None,
            "notes": "Manual entry",
        })
        _save_trades_ledger(trades, sync_github=sync_gh_toggle, commit_msg=f"Manual trade {m_sym}")
        st.rerun()

if not trades:
    st.info("No trades in `profit_analyser_trades` yet. Visit scanner pages with **Auto-Promote Setups to Ledger** enabled, add a pick, or log a manual trade above.")
else:
    ledger_rows = []
    for idx, t in enumerate(trades):
        pnl_rs = _compute_trade_pnl_rs(t)
        proj_rs = _compute_projected_pnl_rs(t)
        sl_risk_rs = _compute_open_sl_risk_rs(t)
        ledger_rows.append({
            "#": idx,
            "Time (IST)": t.get("recorded_at_ist", ""),
            "Source": t.get("source_page", ""),
            "Symbol": t.get("symbol", ""),
            "Qty": t.get("qty", LOT_SIZE),
            "Entry": t.get("entry", 0.0),
            "SL": t.get("sl", 0.0),
            "T1": t.get("t1", 0.0),
            "T2": t.get("t2", 0.0),
            "Target State": t.get("target_status", "PENDING_TARGET"),
            "Status": t.get("status", "OPEN"),
            "Exit Px": t.get("exit_price"),
            "PnL (₹)": pnl_rs,
            "Proj T1 (₹)": proj_rs,
            "Open SL Risk (₹)": sl_risk_rs,
        })

    ledger_df = pd.DataFrame(ledger_rows)
    st.dataframe(ledger_df, use_container_width=True, hide_index=True)

    u1, u2, u3, u4 = st.columns([2, 1.4, 1.2, 1.2])
    with u1:
        row_choices = {
            i: f"#{i} | {t.get('symbol')} | Entry ₹{t.get('entry')} | [{t.get('status', 'OPEN')}]"
            for i, t in enumerate(trades)
        }
        sel_idx = st.selectbox(
            "Select Trade to Update Outcome",
            options=list(row_choices.keys()),
            format_func=lambda i: row_choices[i],
        )
    with u2:
        new_status = st.selectbox(
            "Outcome Status",
            ["OPEN", "AUTO_TRACKED", "T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT", "SKIPPED"],
            index=["OPEN", "AUTO_TRACKED", "T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT", "SKIPPED"].index(
                str(trades[sel_idx].get("status", "OPEN")).upper()
                if str(trades[sel_idx].get("status", "OPEN")).upper()
                in ("OPEN", "AUTO_TRACKED", "T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT", "SKIPPED")
                else "OPEN"
            ),
        )
    with u3:
        custom_exit_val = st.number_input(
            "Custom Exit Price (₹, optional)",
            min_value=0.0,
            max_value=5000.0,
            value=float(trades[sel_idx].get("exit_price") or 0.0),
            step=0.05,
        )
    with u4:
        st.markdown("<br>", unsafe_allow_html=True)
        if st.button("💾 Update Trade", use_container_width=True):
            trades[sel_idx]["status"] = new_status
            trades[sel_idx]["exit_price"] = custom_exit_val if custom_exit_val > 0 else None
            if new_status == "T1_HIT":
                trades[sel_idx]["t1_hit"] = True
                trades[sel_idx]["target_status"] = "T1_TARGET_HIT"
            elif new_status == "T2_HIT":
                trades[sel_idx]["t1_hit"] = True
                trades[sel_idx]["t2_hit"] = True
                trades[sel_idx]["target_status"] = "T2_TARGET_HIT"
            elif new_status == "SL_HIT":
                trades[sel_idx]["sl_hit"] = True
                trades[sel_idx]["target_status"] = "SL_BREACHED"
            _save_trades_ledger(
                trades,
                sync_github=sync_gh_toggle,
                commit_msg=f"Update trade #{sel_idx} -> {new_status}",
            )
            st.rerun()

    if closed_trades:
        cum_pnl = pd.Series([_compute_trade_pnl_rs(t) for t in closed_trades]).cumsum()
        fig_pnl = go.Figure()
        fig_pnl.add_trace(
            go.Scatter(
                x=list(range(1, len(cum_pnl) + 1)),
                y=cum_pnl,
                mode="lines+markers",
                name="Cumulative Closed PnL (₹)",
                line=dict(color="#00E676", width=2.2),
            )
        )
        fig_pnl.add_hline(y=0, line_dash="dash", line_color="#888888")
        fig_pnl.update_layout(
            template="plotly_dark",
            height=300,
            margin=dict(l=10, r=20, t=25, b=25),
            xaxis_title="Closed Trade #",
            yaxis_title="Cumulative PnL (₹)",
        )
        st.plotly_chart(fig_pnl, use_container_width=True)

st.markdown("---")

# ---------------------------------------------------------
# 5. HISTORICAL LEDGER EXPLORER (DATES, WEEKS, MONTHS, YEARS & ALL PAGES)
# ---------------------------------------------------------
st.markdown("### 📚 Historical Ledger & All-Pages Archive")

tab_ledger_hist, tab_rollups, tab_tracker_hist = st.tabs([
    "🗓️ Filtered Trade Ledger",
    "📊 Date / Week / Month / Year & Page Rollups",
    "📡 Full Tracker Log History",
])

with tab_ledger_hist:
    if history_df.empty:
        st.info("No historical trades recorded yet.")
    else:
        f1, f2, f3, f4, f5 = st.columns([1.2, 1.2, 1.2, 1.6, 1.4])
        years_opts = ["All"] + sorted([y for y in history_df["Year"].unique() if y != "Unknown"], reverse=True)
        months_opts = ["All"] + sorted([m for m in history_df["Month"].unique() if m != "Unknown"], reverse=True)
        weeks_opts = ["All"] + sorted([w for w in history_df["Week"].unique() if w != "Unknown"], reverse=True)
        pages_opts = ["All"] + sorted(history_df["Page"].unique())
        status_opts = ["All"] + sorted(history_df["Status"].unique())

        with f1:
            sel_year = st.selectbox("Year", years_opts, key="hist_yr")
        with f2:
            sel_month = st.selectbox("Month", months_opts, key="hist_mo")
        with f3:
            sel_week = st.selectbox("Week", weeks_opts, key="hist_wk")
        with f4:
            sel_page = st.selectbox("Page / Source", pages_opts, key="hist_pg")
        with f5:
            sel_status = st.selectbox("Status", status_opts, key="hist_st")

        filtered_hist = history_df.copy()
        if sel_year != "All":
            filtered_hist = filtered_hist[filtered_hist["Year"] == sel_year]
        if sel_month != "All":
            filtered_hist = filtered_hist[filtered_hist["Month"] == sel_month]
        if sel_week != "All":
            filtered_hist = filtered_hist[filtered_hist["Week"] == sel_week]
        if sel_page != "All":
            filtered_hist = filtered_hist[filtered_hist["Page"] == sel_page]
        if sel_status != "All":
            filtered_hist = filtered_hist[filtered_hist["Status"] == sel_status]

        valid_dates = pd.to_datetime(filtered_hist["Date"], errors="coerce").dropna()
        if not valid_dates.empty:
            min_d = valid_dates.min().date()
            max_d = valid_dates.max().date()
            date_range = st.date_input(
                "Date Range (IST)",
                value=(min_d, max_d),
                min_value=min_d,
                max_value=max_d,
                key="hist_dr",
            )
            if isinstance(date_range, tuple) and len(date_range) == 2:
                start_d, end_d = date_range
                d_series = pd.to_datetime(filtered_hist["Date"], errors="coerce").dt.date
                filtered_hist = filtered_hist[(d_series >= start_d) & (d_series <= end_d)]

        f_closed = filtered_hist[filtered_hist["Is_Closed"]]
        f_pnl = round(float(f_closed["PnL (₹)"].sum()), 2) if not f_closed.empty else 0.0
        f_wins = int(f_closed["Is_Win"].sum()) if not f_closed.empty else 0
        f_losses = int(f_closed["Is_Loss"].sum()) if not f_closed.empty else 0
        st.caption(
            f"Showing **{len(filtered_hist)}** trades • Closed: **{len(f_closed)}** ({f_wins}W / {f_losses}L) • "
            f"Filtered Closed PnL: **₹{f_pnl:+,.2f}**"
        )

        display_cols = [
            "Time (IST)", "Date", "Week", "Month", "Page", "Symbol",
            "Side", "Qty", "Entry", "SL", "T1", "T2", "Target State", "Status", "Exit Px", "PnL (₹)", "Proj T1 PnL (₹)", "Notes"
        ]
        st.dataframe(filtered_hist[display_cols], use_container_width=True, hide_index=True)

        d_col1, d_col2 = st.columns(2)
        with d_col1:
            st.download_button(
                "⬇️ Download Filtered Ledger (CSV)",
                data=filtered_hist[display_cols].to_csv(index=False).encode("utf-8"),
                file_name=f"profit_analyser_filtered_{today_ist_str}.csv",
                mime="text/csv",
                use_container_width=True,
            )
        with d_col2:
            st.download_button(
                "⬇️ Download Full Ledger Backup (JSON)",
                data=json.dumps(trades, indent=2).encode("utf-8"),
                file_name=f"profit_analyser_ledger_backup_{today_ist_str}.json",
                mime="application/json",
                use_container_width=True,
            )

with tab_rollups:
    if history_df.empty:
        st.info("No trade history available for period rollups yet.")
    else:
        r1, r2 = st.columns(2)
        with r1:
            st.markdown("#### 📅 Daily Performance")
            st.dataframe(_summarize_period(history_df, "Date"), use_container_width=True, hide_index=True)

            st.markdown("#### 🗓️ Monthly Performance")
            st.dataframe(_summarize_period(history_df, "Month"), use_container_width=True, hide_index=True)

        with r2:
            st.markdown("#### 📆 Weekly Performance")
            st.dataframe(_summarize_period(history_df, "Week"), use_container_width=True, hide_index=True)

            st.markdown("#### 🧭 By Page / Scanner Source")
            st.dataframe(_summarize_period(history_df, "Page"), use_container_width=True, hide_index=True)

        st.markdown("#### 🏛️ Yearly Performance")
        st.dataframe(_summarize_period(history_df, "Year"), use_container_width=True, hide_index=True)

with tab_tracker_hist:
    if tracker_df.empty:
        st.info("No rows in `data/market_tracker_log.csv` or `market_tracker_df`.")
    else:
        t_df = tracker_df.copy()
        t_dt = pd.to_datetime(t_df["recorded_at_ist"], errors="coerce")
        t_df["Date"] = t_dt.dt.strftime("%Y-%m-%d").fillna("Unknown")
        t_df["Month"] = t_dt.dt.strftime("%Y-%m").fillna("Unknown")

        tf1, tf2, tf3 = st.columns(3)
        with tf1:
            t_pages = ["All"] + sorted(t_df["page"].dropna().astype(str).unique())
            sel_t_page = st.selectbox("Tracker Page", t_pages, key="trk_pg")
        with tf2:
            t_dates = ["All"] + sorted(t_df["Date"].unique(), reverse=True)
            sel_t_date = st.selectbox("Tracker Date", t_dates, key="trk_dt")
        with tf3:
            t_sym_query = st.text_input("Filter Symbol", value="", placeholder="e.g., NIFTY", key="trk_sym")

        if sel_t_page != "All":
            t_df = t_df[t_df["page"].astype(str) == sel_t_page]
        if sel_t_date != "All":
            t_df = t_df[t_df["Date"] == sel_t_date]
        if t_sym_query.strip():
            t_df = t_df[t_df["symbol"].astype(str).str.contains(t_sym_query.strip(), case=False, na=False)]

        st.caption(f"Total matching tracker snapshots: **{len(t_df)}** (out of {len(tracker_df)} total rows)")
        st.dataframe(
            t_df.sort_values("recorded_at_ist", ascending=False)[
                ["recorded_at_ist", "bucket_ist", "page", "category", "symbol", "ltp", "pcr", "max_pain", "entry", "sl", "t1", "t2", "verdict", "trigger_status"]
            ],
            use_container_width=True,
            hide_index=True,
        )

end_of_page_auto_record("App_And_Profit_Analyser")
