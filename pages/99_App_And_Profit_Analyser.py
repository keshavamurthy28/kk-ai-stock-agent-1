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

from utils.auto_end_recorder import (
    _fetch_ledger_from_github,
    _gh_config,
    _load_ledger_trades,
    _load_tracker_df,
    _merge_trades_by_id,
    _save_ledger_trades,
    end_of_page_auto_record,
    evaluate_target_progress,
    fetch_latest_prices_for_trades,
)

st.set_page_config(
    page_title="Permanent Ledger & Target Accuracy Analyser",
    layout="wide",
)

IST_ZONE = ZoneInfo("Asia/Kolkata")
LEDGER_JSON_PATH = Path("data/profit_analyser_ledger.json")
LOT_SIZE = 65


def _now_ist() -> datetime:
    return datetime.now(IST_ZONE)


def _is_market_open_ist(dt_ist: datetime) -> bool:
    return dt_ist.weekday() < 5 and dt_time(9, 15) <= dt_ist.time() <= dt_time(15, 30)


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


def _compute_projected_t1_pnl_rs(trade: dict[str, Any]) -> float:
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


def _compute_projected_t2_pnl_rs(trade: dict[str, Any]) -> float:
    status = str(trade.get("status", "OPEN")).upper()
    if status in ("T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT"):
        return _compute_trade_pnl_rs(trade)
    if status == "SKIPPED":
        return 0.0
    qty = max(int(trade.get("qty", LOT_SIZE) or LOT_SIZE), 1)
    entry = float(trade.get("entry", 0.0) or 0.0)
    t2 = float(trade.get("t2", 0.0) or 0.0)
    if entry > 0 and t2 > 0:
        return round((t2 - entry) * qty, 2)
    return 0.0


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
        is_closed = status_u in ("T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT")
        t1_hit = bool(t.get("t1_hit", False)) or status_u in ("T1_HIT", "T2_HIT")
        t2_hit = bool(t.get("t2_hit", False)) or status_u == "T2_HIT"
        sl_hit = bool(t.get("sl_hit", False)) or status_u == "SL_HIT"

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
            "Latest Px": float(t.get("last_observed_px") or t.get("entry") or 0.0),
            "T1_Hit": t1_hit,
            "T2_Hit": t2_hit,
            "SL_Hit": sl_hit,
            "Target Outcome": "T2_HIT" if t2_hit else ("T1_HIT" if t1_hit else ("SL_HIT" if sl_hit else "PENDING")),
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
        closed_grp = grp[grp["Is_Closed"]]
        realized = round(float(closed_grp["Realized PnL (₹)"].sum()), 2) if not closed_grp.empty else 0.0
        proj_t1 = round(float(grp["Proj T1 PnL (₹)"].sum()), 2)
        proj_t2 = round(float(grp["Proj T2 PnL (₹)"].sum()), 2)
        wins_cnt = int(closed_grp["Is_Win"].sum()) if not closed_grp.empty else 0
        losses_cnt = int(closed_grp["Is_Loss"].sum()) if not closed_grp.empty else 0
        out_rows.append({
            group_col: str(key),
            "Projected": n,
            "T1 Hits": f"{t1_cnt} ({round((t1_cnt / n) * 100, 1) if n else 0.0}%)",
            "T2 Hits": f"{t2_cnt} ({round((t2_cnt / n) * 100, 1) if n else 0.0}%)",
            "SL Hits": f"{sl_cnt} ({round((sl_cnt / n) * 100, 1) if n else 0.0}%)",
            "W / L": f"{wins_cnt}W / {losses_cnt}L",
            "Realized PnL (₹)": realized,
            "Proj T1 (₹)": proj_t1,
            "Proj T2 (₹)": proj_t2,
        })
    res = pd.DataFrame(out_rows)
    return res.sort_values(group_col, ascending=False).reset_index(drop=True)


# ---------------------------------------------------------
# HEADER & TOP CONTROLS
# ---------------------------------------------------------
now_ist = _now_ist()
today_ist_str = now_ist.strftime("%Y-%m-%d")
market_open = _is_market_open_ist(now_ist)
gh_token_present, gh_repo, gh_branch, gh_ledger_path = _gh_config()

h1, h2 = st.columns([3, 1.35])
with h1:
    st.title("📒 Permanent Cross-Check Ledger & Target Accuracy")
    st.markdown(
        "Auto-fetches latest prices inside **Profit Analyser**, logs every setup pulled across **all pages** "
        "without lockouts, tracks **projected setups vs Target 1, Target 2 & Stop-Loss hits**, and keeps a "
        "permanent ledger across **dates, weeks, months & years**."
    )

with h2:
    st.markdown("<br>", unsafe_allow_html=True)
    b1, b2, b3 = st.columns([1.15, 1.15, 1.0])
    pull_gh_clicked = False
    with b1:
        if st.button("🔄 Auto-Fetch & Sync", type="primary", use_container_width=True):
            st.cache_data.clear()
            st.rerun()
    with b2:
        if st.button("☁️ Pull GH", use_container_width=True):
            pull_gh_clicked = True
    with b3:
        sync_gh_toggle = st.toggle(
            "GH Sync",
            value=bool(st.session_state.get("auto_sync_github_ledger", bool(gh_token_present))),
        )
        st.session_state["auto_sync_github_ledger"] = sync_gh_toggle

    status_badge = "🟢 Market Open" if market_open else "🟡 Market Closed"
    gh_badge = "☁️ GH Token Ready" if gh_token_present else "💾 Local/Session Only"
    st.caption(f"{status_badge} • {gh_badge} • **{now_ist.strftime('%I:%M:%S %p IST')}**")

st.markdown("---")

# ---------------------------------------------------------
# 1. CONTINUOUS RECORDING & AUTO-FETCH SETTINGS (NO LOCKOUT)
# ---------------------------------------------------------
c1, c2, c3, c4 = st.columns([1.3, 1.4, 1.4, 1.5])
with c1:
    default_lots = st.selectbox(f"📦 Default Lots (1 Lot = {LOT_SIZE})", [1, 2, 4, 8], index=0)
with c2:
    auto_all_pages = st.checkbox("Auto-Record All Pages", value=bool(st.session_state.get("auto_record_all_pages", True)))
    st.session_state["auto_record_all_pages"] = auto_all_pages
with c3:
    auto_promote = st.checkbox("Auto-Add Pulled Setups to Ledger", value=bool(st.session_state.get("auto_promote_to_ledger", True)))
    st.session_state["auto_promote_to_ledger"] = auto_promote
with c4:
    auto_fetch_px = st.checkbox("Auto-Fetch Latest Prices & Check T1/T2/SL", value=bool(st.session_state.get("auto_fetch_prices_in_ledger", True)))
    st.session_state["auto_fetch_prices_in_ledger"] = auto_fetch_px

    auto_close_targets = st.checkbox("Auto-Close Status on T1/T2/SL Hit", value=bool(st.session_state.get("auto_close_on_target_or_sl", True)))
    st.session_state["auto_close_on_target_or_sl"] = auto_close_targets

trades = _load_ledger_trades(pull_remote=pull_gh_clicked)
if pull_gh_clicked:
    gh_list = _fetch_ledger_from_github()
    if isinstance(gh_list, list) and gh_list:
        trades = _merge_trades_by_id(trades, gh_list)

tracker_df = _load_tracker_df()

fetched_px_map: dict[str, float] = {}
if auto_fetch_px and trades:
    fetched_px_map = fetch_latest_prices_for_trades(trades, tracker_df)

trades, eval_changed = evaluate_target_progress(
    trades=trades,
    tracker_df=tracker_df,
    auto_close_on_target_or_sl=auto_close_targets,
    fetched_prices=fetched_px_map,
)
if eval_changed or pull_gh_clicked:
    _save_ledger_trades(trades, "Auto-fetch prices & evaluate T1/T2/SL targets")

ledger_df = _build_ledger_df(trades)

# ---------------------------------------------------------
# 2. PROJECTED vs TARGET 1 / TARGET 2 / SL ACCURACY SUMMARY
# ---------------------------------------------------------
total_projected = len(ledger_df)
t1_hits = int(ledger_df["T1_Hit"].sum()) if not ledger_df.empty else 0
t2_hits = int(ledger_df["T2_Hit"].sum()) if not ledger_df.empty else 0
sl_hits = int(ledger_df["SL_Hit"].sum()) if not ledger_df.empty else 0
pending_cnt = max(total_projected - (t1_hits + sl_hits), 0)

t1_rate = round((t1_hits / total_projected) * 100.0, 1) if total_projected else 0.0
t2_rate = round((t2_hits / total_projected) * 100.0, 1) if total_projected else 0.0
sl_rate = round((sl_hits / total_projected) * 100.0, 1) if total_projected else 0.0

closed_df = ledger_df[ledger_df["Is_Closed"]] if not ledger_df.empty else pd.DataFrame()
realized_total = round(float(closed_df["Realized PnL (₹)"].sum()), 2) if not closed_df.empty else 0.0
proj_t1_total = round(float(ledger_df["Proj T1 PnL (₹)"].sum()), 2) if not ledger_df.empty else 0.0
proj_t2_total = round(float(ledger_df["Proj T2 PnL (₹)"].sum()), 2) if not ledger_df.empty else 0.0

m1, m2, m3, m4, m5, m6 = st.columns(6)
m1.metric("Projected Setups", f"{total_projected}", f"Pending: {pending_cnt}")
m2.metric("Target 1 (T1) Hits", f"{t1_hits} ({t1_rate:.1f}%)", f"Proj T1: ₹{proj_t1_total:+,.0f}")
m3.metric("Target 2 (T2) Hits", f"{t2_hits} ({t2_rate:.1f}%)", f"Proj T2: ₹{proj_t2_total:+,.0f}")
m4.metric("Stop-Loss (SL) Hits", f"{sl_hits} ({sl_rate:.1f}%)", "Risk Breached")
m5.metric("Realized PnL (₹)", f"₹{realized_total:+,.0f}", f"Closed: {len(closed_df)}")
m6.metric("Tracker Log Rows", f"{len(tracker_df)}", f"Auto-Fetched: {len(fetched_px_map)} px")

st.markdown("---")

# ---------------------------------------------------------
# 3. BY-PAGE ACCURACY & PROFIT SCORECARD
# ---------------------------------------------------------
st.markdown("### 🧭 Page-by-Page Projected Setups, Target 1 / Target 2 / SL Hits & PnL")
if ledger_df.empty:
    st.info("No projected setups in the ledger yet. Visit scanner pages or log a setup below.")
else:
    st.dataframe(_rollup_table(ledger_df, "Page"), use_container_width=True, hide_index=True)

st.markdown("---")

# ---------------------------------------------------------
# 4. COMPLETE LEDGER & MANUAL OUTCOME ADJUSTMENT
# ---------------------------------------------------------
st.markdown("### 📋 Master Cross-Check Ledger")

with st.expander("➕ Add Setup Manually to Ledger", expanded=False):
    a1, a2, a3, a4, a5, a6, a7 = st.columns([1.4, 1.3, 0.9, 1.0, 1.0, 1.0, 1.0])
    with a1:
        add_page = st.text_input("Source Page", value="App_And_Profit_Analyser")
    with a2:
        add_sym = st.text_input("Symbol", value="NIFTY_ATM_CE")
    with a3:
        add_lots = st.number_input("Lots", min_value=1, max_value=100, value=default_lots, step=1)
    with a4:
        add_entry = st.number_input("Entry (₹)", min_value=0.05, max_value=100000.0, value=120.0, step=0.5)
    with a5:
        add_sl = st.number_input("SL (₹)", min_value=0.05, max_value=100000.0, value=96.0, step=0.5)
    with a6:
        add_t1 = st.number_input("T1 (₹)", min_value=0.05, max_value=100000.0, value=156.0, step=0.5)
    with a7:
        add_t2 = st.number_input("T2 (₹)", min_value=0.05, max_value=100000.0, value=198.0, step=0.5)

    if st.button("💾 Append to Permanent Ledger"):
        trades.append({
            "trade_id": f"MAN_{_now_ist().strftime('%Y%m%d_%H%M%S')}_{add_sym}",
            "recorded_at_ist": _now_ist().strftime("%Y-%m-%d %H:%M:%S"),
            "bucket_ist": _now_ist().strftime("%Y-%m-%d %H:%M"),
            "source_page": add_page.strip() or "App_And_Profit_Analyser",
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
            "notes": "Manual ledger entry",
        })
        _save_ledger_trades(trades, f"Append setup {add_sym}")
        st.rerun()

if not ledger_df.empty:
    f1, f2, f3, f4, f5 = st.columns([1.1, 1.1, 1.1, 1.6, 1.3])
    years_opts = ["All"] + sorted([y for y in ledger_df["Year"].unique() if y != "Unknown"], reverse=True)
    months_opts = ["All"] + sorted([m for m in ledger_df["Month"].unique() if m != "Unknown"], reverse=True)
    weeks_opts = ["All"] + sorted([w for w in ledger_df["Week"].unique() if w != "Unknown"], reverse=True)
    pages_opts = ["All"] + sorted(ledger_df["Page"].unique())
    outcomes_opts = ["All"] + sorted(ledger_df["Target Outcome"].unique())

    with f1:
        sel_yr = st.selectbox("Year", years_opts, key="f_yr")
    with f2:
        sel_mo = st.selectbox("Month", months_opts, key="f_mo")
    with f3:
        sel_wk = st.selectbox("Week", weeks_opts, key="f_wk")
    with f4:
        sel_pg = st.selectbox("Page", pages_opts, key="f_pg")
    with f5:
        sel_oc = st.selectbox("Target / SL", outcomes_opts, key="f_oc")

    view_df = ledger_df.copy()
    if sel_yr != "All":
        view_df = view_df[view_df["Year"] == sel_yr]
    if sel_mo != "All":
        view_df = view_df[view_df["Month"] == sel_mo]
    if sel_wk != "All":
        view_df = view_df[view_df["Week"] == sel_wk]
    if sel_pg != "All":
        view_df = view_df[view_df["Page"] == sel_pg]
    if sel_oc != "All":
        view_df = view_df[view_df["Target Outcome"] == sel_oc]

    valid_dates = pd.to_datetime(view_df["Date"], errors="coerce").dropna()
    if not valid_dates.empty:
        min_d, max_d = valid_dates.min().date(), valid_dates.max().date()
        dr = st.date_input("Date Range (IST)", value=(min_d, max_d), min_value=min_d, max_value=max_d, key="f_dr")
        if isinstance(dr, tuple) and len(dr) == 2:
            d_ser = pd.to_datetime(view_df["Date"], errors="coerce").dt.date
            view_df = view_df[(d_ser >= dr[0]) & (d_ser <= dr[1])]

    cols_show = [
        "#", "Time (IST)", "Date", "Week", "Month", "Page", "Symbol",
        "Entry", "SL", "T1", "T2", "Latest Px", "Target Outcome", "Status",
        "Realized PnL (₹)", "Proj T1 PnL (₹)", "Proj T2 PnL (₹)", "Notes"
    ]
    st.dataframe(view_df[cols_show], use_container_width=True, hide_index=True)

    # Manual status / exit override
    o1, o2, o3, o4 = st.columns([2.3, 1.3, 1.2, 1.2])
    with o1:
        idx_map = {
            i: f"#{i} | [{t.get('source_page')}] {t.get('symbol')} | Ent ₹{t.get('entry')} | [{t.get('status')}]"
            for i, t in enumerate(trades)
        }
        pick_i = st.selectbox("Select Ledger Row to Override Outcome", options=list(idx_map.keys()), format_func=lambda i: idx_map[i], key="ov_i")
    with o2:
        ov_status = st.selectbox("Status", ["AUTO_TRACKED", "OPEN", "T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT", "SKIPPED"], key="ov_st")
    with o3:
        ov_px = st.number_input("Exit Price (₹)", min_value=0.0, max_value=100000.0, value=float(trades[pick_i].get("exit_price") or 0.0), step=0.05, key="ov_px")
    with o4:
        st.markdown("<br>", unsafe_allow_html=True)
        if st.button("Update Row", use_container_width=True):
            trades[pick_i]["status"] = ov_status
            trades[pick_i]["exit_price"] = ov_px if ov_px > 0 else None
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

    ex1, ex2 = st.columns(2)
    with ex1:
        st.download_button(
            "⬇️ Export Filtered Ledger (CSV)",
            data=view_df[cols_show].to_csv(index=False).encode("utf-8"),
            file_name=f"ledger_{today_ist_str}.csv",
            mime="text/csv",
            use_container_width=True,
        )
    with ex2:
        st.download_button(
            "⬇️ Export Full Ledger JSON",
            data=json.dumps(trades, indent=2).encode("utf-8"),
            file_name=f"ledger_full_{today_ist_str}.json",
            mime="application/json",
            use_container_width=True,
        )

st.markdown("---")

# ---------------------------------------------------------
# 5. DATE / WEEK / MONTH / YEAR ROLLUPS & RAW TRACKER LOG
# ---------------------------------------------------------
st.markdown("### 📅 Period Rollups (Day / Week / Month / Year) & Raw Tracker Log")
t_roll, t_raw = st.tabs(["📊 Day / Week / Month / Year Rollups", "📡 Raw market_tracker_log.csv"])

with t_roll:
    if ledger_df.empty:
        st.info("No data for period rollups yet.")
    else:
        r1, r2 = st.columns(2)
        with r1:
            st.markdown("#### Daily Rollup")
            st.dataframe(_rollup_table(ledger_df, "Date"), use_container_width=True, hide_index=True)
            st.markdown("#### Monthly Rollup")
            st.dataframe(_rollup_table(ledger_df, "Month"), use_container_width=True, hide_index=True)
        with r2:
            st.markdown("#### Weekly Rollup")
            st.dataframe(_rollup_table(ledger_df, "Week"), use_container_width=True, hide_index=True)
            st.markdown("#### Yearly Rollup")
            st.dataframe(_rollup_table(ledger_df, "Year"), use_container_width=True, hide_index=True)

with t_raw:
    if tracker_df.empty:
        st.info("No tracker log rows yet.")
    else:
        st.dataframe(tracker_df.sort_values("recorded_at_ist", ascending=False), use_container_width=True, hide_index=True)

end_of_page_auto_record("App_And_Profit_Analyser")
