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


def _load_initial_trades() -> list[dict[str, Any]]:
    if "profit_analyser_trades" in st.session_state and isinstance(st.session_state["profit_analyser_trades"], list):
        return list(st.session_state["profit_analyser_trades"])

    if LEDGER_JSON_PATH.exists():
        try:
            raw = json.loads(LEDGER_JSON_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                st.session_state["profit_analyser_trades"] = raw
                return list(raw)
        except Exception:
            pass

    st.session_state["profit_analyser_trades"] = []
    return []


def _save_trades_ledger(trades: list[dict[str, Any]]) -> None:
    st.session_state["profit_analyser_trades"] = trades
    try:
        LEDGER_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
        LEDGER_JSON_PATH.write_text(json.dumps(trades, indent=2), encoding="utf-8")
    except Exception:
        pass


def _sync_ledger_to_github(trades: list[dict[str, Any]], commit_msg: str) -> bool:
    """Optional GitHub sync when GITHUB_TOKEN is configured in st.secrets."""
    try:
        token = st.secrets.get("GITHUB_TOKEN")
        repo = st.secrets.get("GITHUB_REPO", "keshavamurthy28/kk-ai-stock-agent-1")
        branch = st.secrets.get("GITHUB_BRANCH", "main")
        gh_path = st.secrets.get("GITHUB_LEDGER_PATH", "data/profit_analyser_ledger.json")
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


def _compute_trade_pnl_rs(trade: dict[str, Any]) -> float:
    """Computes realized/settled PnL (₹) based on outcome status, or 0.0 if still OPEN/SKIPPED."""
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
            return round((float(exit_px) - entry) * qty, 2)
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


def _compute_open_sl_risk_rs(trade: dict[str, Any]) -> float:
    """Computes worst-case stop-loss risk (₹) if trade is still active/open."""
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


# ---------------------------------------------------------
# HEADER & TOP BAR
# ---------------------------------------------------------
now_ist = _now_ist()
today_ist_str = now_ist.strftime("%Y-%m-%d")
market_open = _is_market_open_ist(now_ist)

h1, h2 = st.columns([3, 1.2])
with h1:
    st.title("🛡️ App, Risk Guardrail & Profit Analyser")
    st.markdown(
        "Centralized control tower connected to **`market_tracker_log.csv`**, **`live_scanner_picks`**, "
        "and **`profit_analyser_trades`**—enforcing your **daily max-loss cap**, tracking **win/loss outcomes**, "
        "and evaluating **Greeks & PnL expectancy**."
    )

with h2:
    st.markdown("<br>", unsafe_allow_html=True)
    b1, b2 = st.columns([1.2, 1])
    with b1:
        if st.button("🔄 Sync Feeds", type="primary", use_container_width=True):
            st.cache_data.clear()
            st.rerun()
    with b2:
        sync_gh_toggle = st.toggle("GitHub Sync", value=False)
    status_badge = "🟢 Market Open" if market_open else "🟡 Market Closed"
    st.caption(f"{status_badge} • **{now_ist.strftime('%I:%M:%S %p IST')}**")

st.markdown("---")

# ---------------------------------------------------------
# 1. DAILY RISK GUARDRAIL SETTINGS
# ---------------------------------------------------------
st.markdown("### 🚨 Daily Risk Guardrail Configuration")
g1, g2, g3, g4 = st.columns([1.4, 1.4, 1.4, 1.4])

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
    override_guardrail = st.checkbox(
        "Override Guardrail Lockout",
        value=False,
        help="Enable only if you intentionally want to log/add trades after hitting daily loss or trade limits.",
    )

trades = _load_initial_trades()
tracker_df = _load_tracker_df()
live_picks = _flatten_live_scanner_picks()

# Calculate today's IST metrics
today_trades = [
    t for t in trades
    if str(t.get("recorded_at_ist", "")).startswith(today_ist_str)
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
# 2. OVERALL WIN/LOSS & PnL ANALYTICS
# ---------------------------------------------------------
closed_trades = [
    t for t in trades
    if str(t.get("status", "")).upper() in ("T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT")
]
pnls = [_compute_trade_pnl_rs(t) for t in closed_trades]
wins = [p for p in pnls if p > 0]
losses = [p for p in pnls if p < 0]

total_closed_pnl = round(sum(pnls), 2)
win_rate_pct = round((len(wins) / len(closed_trades)) * 100.0, 1) if closed_trades else 0.0
avg_win = round(sum(wins) / len(wins), 2) if wins else 0.0
avg_loss = round(sum(losses) / len(losses), 2) if losses else 0.0
gross_profit = sum(wins)
gross_loss = abs(sum(losses))
profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (float("inf") if gross_profit > 0 else 0.0)
expectancy_rs = round(total_closed_pnl / len(closed_trades), 2) if closed_trades else 0.0

k1, k2, k3, k4, k5, k6 = st.columns(6)
k1.metric("Closed PnL (All)", f"₹{total_closed_pnl:+,.0f}", f"Today: ₹{today_realized_pnl:+,.0f}")
k2.metric("Win Rate", f"{win_rate_pct:.1f}%", f"{len(wins)}W / {len(losses)}L ({len(closed_trades)} closed)")
k3.metric("Avg Win / Avg Loss", f"₹{avg_win:+,.0f}", f"Avg Loss: ₹{avg_loss:+,.0f}")
k4.metric("Profit Factor", f"{profit_factor:.2f}" if profit_factor != float("inf") else "∞", f"Expectancy: ₹{expectancy_rs:+,.0f}/tr")
k5.metric("Open SL Risk (Today)", f"₹{today_open_sl_risk:,.0f}", f"Budget Left: ₹{remaining_loss_budget:,.0f}")
k6.metric("Live Picks / Log Rows", f"{len(live_picks)} / {len(tracker_df)}", f"{len(trades)} ledger trades")

st.markdown("---")

# ---------------------------------------------------------
# 3. LIVE SCANNER PICKS & 5-MIN TRACKER INGESTION
# ---------------------------------------------------------
col_left, col_right = st.columns([1.25, 1.25])

with col_left:
    st.markdown("### ⚡ Active `live_scanner_picks`")
    if not live_picks:
        st.info("No active CE/PE picks in `live_scanner_picks` right now. Open `Index Options Alpha Sniper` or `Index` to populate picks.")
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
                "status": "OPEN",
                "exit_price": None,
                "notes": chosen_pick["notes"],
            }
            trades.append(new_trade)
            _save_trades_ledger(trades)
            if sync_gh_toggle:
                _sync_ledger_to_github(trades, f"Add trade {chosen_pick['symbol']}")
            st.success(f"Added `{chosen_pick['symbol']}` to Profit Analyser ledger.")
            st.rerun()

with col_right:
    st.markdown("### 📡 Recent `market_tracker_log.csv` Snapshots")
    if tracker_df.empty:
        st.info("No 5-minute tracker rows found yet in `data/market_tracker_log.csv` or session state.")
    else:
        recent_t = tracker_df.sort_values("recorded_at_ist", ascending=False).head(15)
        st.dataframe(
            recent_t[["recorded_at_ist", "page", "symbol", "ltp", "pcr", "entry", "sl", "t1", "verdict"]],
            use_container_width=True,
            hide_index=True,
        )

        # Import latest valid tracker row if not already in trades
        valid_rows = recent_t[recent_t["opt_type"].isin(["CE", "PE"]) & (recent_t["entry"].fillna(0) > 0)]
        if not valid_rows.empty:
            top_row = valid_rows.iloc[0]
            existing_buckets = {t.get("trade_id") for t in trades}
            import_id = f"TRK_{top_row['page']}_{top_row['bucket_ist']}_{top_row['symbol']}"
            if st.button(
                f"📥 Import Latest Snapshot ({top_row['symbol']} @ {top_row['bucket_ist']})",
                disabled=guardrail_blocked or (import_id in existing_buckets),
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
                    "status": "OPEN",
                    "exit_price": None,
                    "notes": f"Imported from tracker ({top_row['verdict']})",
                }
                trades.append(imported)
                _save_trades_ledger(trades)
                if sync_gh_toggle:
                    _sync_ledger_to_github(trades, f"Import tracker row {top_row['symbol']}")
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
            "status": "OPEN",
            "exit_price": None,
            "notes": "Manual entry",
        })
        _save_trades_ledger(trades)
        if sync_gh_toggle:
            _sync_ledger_to_github(trades, f"Manual trade {m_sym}")
        st.rerun()

if not trades:
    st.info("No trades in `profit_analyser_trades` yet. Add a pick from `live_scanner_picks`, import a tracker snapshot, or log a manual trade above.")
else:
    ledger_rows = []
    for idx, t in enumerate(trades):
        pnl_rs = _compute_trade_pnl_rs(t)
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
            "Status": t.get("status", "OPEN"),
            "Exit Px": t.get("exit_price"),
            "PnL (₹)": pnl_rs,
            "Open SL Risk (₹)": sl_risk_rs,
        })

    ledger_df = pd.DataFrame(ledger_rows)
    st.dataframe(ledger_df, use_container_width=True, hide_index=True)

    # Outcome updater for any trade row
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
            ["OPEN", "T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT", "SKIPPED"],
            index=["OPEN", "T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT", "SKIPPED"].index(
                str(trades[sel_idx].get("status", "OPEN")).upper()
                if str(trades[sel_idx].get("status", "OPEN")).upper()
                in ("OPEN", "T1_HIT", "T2_HIT", "SL_HIT", "TIME_EXIT", "SKIPPED")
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
            _save_trades_ledger(trades)
            if sync_gh_toggle:
                _sync_ledger_to_github(trades, f"Update trade #{sel_idx} -> {new_status}")
            st.rerun()

    # Cumulative PnL curve for closed trades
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
from utils.auto_end_recorder import end_of_page_auto_record
end_of_page_auto_record("App_And_Profit_Analyser")
