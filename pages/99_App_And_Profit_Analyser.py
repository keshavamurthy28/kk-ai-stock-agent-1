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

from utils.auto_end_recorder import (
    _fetch_ledger_from_github,
    _gh_config,
    _load_ledger_trades,
    _load_tracker_df,
    _merge_trades_by_id,
    _save_ledger_trades,
    canonical_page_name,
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
    qty = max(int(float(trade.get("qty", LOT_SIZE) or LOT_SIZE)), 1)
    entry = float(trade.get("entry", 0.0) or 0.0)
    sl = float(trade.get("sl", entry * 0.80) or entry * 0.80)
    t1 = float(trade.get("t1", entry * 1.30) or entry * 1.30)
    t2 = float(trade.get("t2", entry * 1.65) or entry * 1.65)
    side = str(trade.get("side", "BUY")).upper()
    is_short = "SELL" in side or "SHORT" in side
    exit_px = trade.get("exit_price")

    if status in ("OPEN", "AUTO_TRACKED", "SKIPPED"):
        return 0.0

    px_used = 0.0
    if exit_px is not None and str(exit_px).strip() != "":
        try:
            px_used = float(exit_px)
        except ValueError:
            px_used = 0.0

    if px_used <= 0:
        if status == "SL_HIT":
            px_used = sl
        elif status == "T1_HIT":
            px_used = t1
        elif status == "T2_HIT":
            px_used = t2
        elif status == "TIME_EXIT":
            px_used = entry

    if px_used <= 0:
        return 0.0
    diff = (entry - px_used) if is_short else (px_used - entry)
    return round(diff * qty, 2)


def _compute_projected_t1_pnl_rs(trade: dict[str, Any]) -> float:
    status = str(trade.get("status", "OPEN")).upper()
    if status in ("T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT"):
        return _compute_trade_pnl_rs(trade)
    if status == "SKIPPED":
        return 0.0
    qty = max(int(float(trade.get("qty", LOT_SIZE) or LOT_SIZE)), 1)
    entry = float(trade.get("entry", 0.0) or 0.0)
    t1 = float(trade.get("t1", 0.0) or 0.0)
    side = str(trade.get("side", "BUY")).upper()
    is_short = "SELL" in side or "SHORT" in side
    if entry > 0 and t1 > 0:
        diff = (entry - t1) if is_short else (t1 - entry)
        return round(diff * qty, 2)
    return 0.0


def _compute_projected_t2_pnl_rs(trade: dict[str, Any]) -> float:
    status = str(trade.get("status", "OPEN")).upper()
    if status in ("T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT"):
        return _compute_trade_pnl_rs(trade)
    if status == "SKIPPED":
        return 0.0
    qty = max(int(float(trade.get("qty", LOT_SIZE) or LOT_SIZE)), 1)
    entry = float(trade.get("entry", 0.0) or 0.0)
    t2 = float(trade.get("t2", 0.0) or 0.0)
    side = str(trade.get("side", "BUY")).upper()
    is_short = "SELL" in side or "SHORT" in side
    if entry > 0 and t2 > 0:
        diff = (entry - t2) if is_short else (t2 - entry)
        return round(diff * qty, 2)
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
            time_only = dt_ist.strftime("%H:%M:%S")
            week_str = f"{iso_cal.year}-W{int(iso_cal.week):02d}"
            month_str = dt_ist.strftime("%Y-%m")
            year_str = dt_ist.strftime("%Y")
            ts_str = dt_ist.strftime("%Y-%m-%d %H:%M:%S")
        else:
            date_str = str(t.get("Date") or "Unknown")
            time_only = str(t.get("Time") or "")
            week_str = str(t.get("Week") or "Unknown")
            month_str = str(t.get("Month") or "Unknown")
            year_str = str(t.get("Year") or "Unknown")
            ts_str = str(t.get("recorded_at_ist", ""))

        rows.append({
            "#": idx,
            "trade_id": str(t.get("trade_id", "")),
            "Time (IST)": ts_str,
            "Time Only": time_only,
            "Date": date_str,
            "Week": week_str,
            "Month": month_str,
            "Year": year_str,
            "Page": canonical_page_name(str(t.get("source_page") or t.get("page") or "Unknown")),
            "Symbol": str(t.get("symbol", "")),
            "Side": str(t.get("side", "BUY")),
            "Qty": int(float(t.get("qty", LOT_SIZE) or LOT_SIZE)),
            "Entry": float(t.get("entry", 0.0) or 0.0),
            "SL": float(t.get("sl", 0.0) or 0.0),
            "T1": float(t.get("t1", 0.0) or 0.0),
            "T2": float(t.get("t2", 0.0) or 0.0),
            "Latest Px": float(t.get("last_observed_px") or t.get("exit_price") or t.get("entry") or 0.0),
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


def _build_excel_bytes(ledger_df: pd.DataFrame, tracker_df: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        if ledger_df.empty:
            pd.DataFrame(columns=[
                "Date (IST)", "Time (IST)", "Week", "Month", "Source Page", "Symbol",
                "Side", "Qty", "Entry (₹)", "Stop-Loss (₹)", "Target 1 (₹)", "Target 2 (₹)",
                "Latest / Exit Px", "Status", "T1 Hit?", "T2 Hit?", "SL Hit?",
                "Realized PnL (₹)", "Proj T1 PnL (₹)", "Proj T2 PnL (₹)", "Notes"
            ]).to_excel(writer, sheet_name="Master_Ledger", index=False)
        else:
            export_df = pd.DataFrame({
                "Date (IST)": ledger_df["Date"],
                "Time (IST)": ledger_df["Time Only"],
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
        pg = canonical_page_name(str(r.get("Source Page") or r.get("Page") or "Imported_Excel"))
        entry = float(r.get("Entry (₹)") or r.get("Entry") or r.get("entry") or 0.0)
        sl = float(r.get("Stop-Loss (₹)") or r.get("SL") or r.get("sl") or 0.0)
        t1 = float(r.get("Target 1 (₹)") or r.get("T1") or r.get("t1") or 0.0)
        t2 = float(r.get("Target 2 (₹)") or r.get("T2") or r.get("t2") or 0.0)
        latest_px = float(r.get("Latest / Exit Px") or r.get("Latest Px") or entry)
        status = str(r.get("Status") or "AUTO_TRACKED").upper()
        imported.append({
            "trade_id": f"IMP_{date_s.replace('-', '')}_{pg}_{sym}_{idx}",
            "recorded_at_ist": ts_full,
            "bucket_ist": ts_full[:16],
            "source_page": pg,
            "symbol": sym,
            "side": str(r.get("Side") or "BUY").upper(),
            "qty": int(float(r.get("Qty") or LOT_SIZE)),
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
            "exit_price": latest_px if status in ("T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT") else None,
            "notes": str(r.get("Notes") or "Restored from Excel/CSV"),
        })
    return imported


# ---------------------------------------------------------
# HEADER & TOP CONTROLS
# ---------------------------------------------------------
now_ist = _now_ist()
today_ist_str = now_ist.strftime("%Y-%m-%d")
market_open = _is_market_open_ist(now_ist)
gh_token_present, _, _, _ = _gh_config()

h1, h2 = st.columns([2.8, 1.6])
with h1:
    st.title("📒 Permanent Cross-Check Ledger & Target Accuracy")
    st.markdown(
        "Live accuracy & PnL tracker across **all pages**—with **one-click Daily Excel (.xlsx) export** before market close "
        "and **Excel/CSV/JSON upload restore** so you never lose a single day's history."
    )

with h2:
    st.markdown("<br>", unsafe_allow_html=True)
    b1, b2, b3 = st.columns([1.2, 1.0, 1.0])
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
    st.caption(f"{status_badge} • **{now_ist.strftime('%I:%M:%S %p IST')}**")

st.markdown("---")

# ---------------------------------------------------------
# 1. CONTINUOUS TRACKING & EXCEL BACKUP / RESTORE BAR
# ---------------------------------------------------------
c1, c2, c3, c4 = st.columns([1.2, 1.3, 1.4, 1.5])
with c1:
    default_lots = st.selectbox(f"📦 Default Lots (1 Lot = {LOT_SIZE})", [1, 2, 4, 8], index=0)
with c2:
    auto_all_pages = st.checkbox("Auto-Record All Pages", value=bool(st.session_state.get("auto_record_all_pages", True)))
    st.session_state["auto_record_all_pages"] = auto_all_pages
with c3:
    auto_promote = st.checkbox("Auto-Add Pulled Setups to Ledger", value=bool(st.session_state.get("auto_promote_to_ledger", True)))
    st.session_state["auto_promote_to_ledger"] = auto_promote
with c4:
    auto_fetch_px = st.checkbox("Auto-Fetch Prices & Check T1/T2/SL", value=bool(st.session_state.get("auto_fetch_prices_in_ledger", True)))
    st.session_state["auto_fetch_prices_in_ledger"] = auto_fetch_px

    auto_close_targets = st.checkbox("Auto-Close Status on T1/T2/SL Hit", value=bool(st.session_state.get("auto_close_on_target_or_sl", True)))
    st.session_state["auto_close_on_target_or_sl"] = auto_close_targets

trades = _load_ledger_trades(pull_remote=pull_gh_clicked)
if pull_gh_clicked:
    gh_list = _fetch_ledger_from_github()
    if isinstance(gh_list, list) and gh_list:
        trades = _merge_trades_by_id(trades, gh_list)

tracker_df = _load_tracker_df()
fetched_px_map = fetch_latest_prices_for_trades(trades, tracker_df) if (auto_fetch_px and trades) else {}

trades, eval_changed = evaluate_target_progress(
    trades=trades,
    tracker_df=tracker_df,
    auto_close_on_target_or_sl=auto_close_targets,
    fetched_prices=fetched_px_map,
)
if eval_changed or pull_gh_clicked:
    _save_ledger_trades(trades, "Auto-fetch prices & evaluate T1/T2/SL targets")

ledger_df = _build_ledger_df(trades)

# Daily Excel Download + Restore Bar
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
    st.info("No projected setups in the ledger yet. Visit scanner pages, upload a past Excel file, or log a setup below.")
else:
    st.dataframe(_rollup_table(ledger_df, "Page"), use_container_width=True, hide_index=True)

st.markdown("---")

# ---------------------------------------------------------
# 4. MASTER CROSS-CHECK LEDGER & MANUAL OVERRIDE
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
            "notes": "Manual ledger entry",
        })
        _save_ledger_trades(trades, f"Append setup {add_sym}")
        st.rerun()

if not ledger_df.empty:
    cols_show = [
        "#", "Time (IST)", "Date", "Week", "Month", "Page", "Symbol",
        "Entry", "SL", "T1", "T2", "Latest Px", "Target Outcome", "Status",
        "Realized PnL (₹)", "Proj T1 PnL (₹)", "Proj T2 PnL (₹)", "Notes"
    ]
    st.dataframe(ledger_df[cols_show], use_container_width=True, hide_index=True)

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
