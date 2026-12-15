from datetime import datetime, time as dt_time
import hashlib
from io import StringIO
from pathlib import Path
import sys

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import pytz
import requests
import streamlit as st
import yfinance as yf

st.set_page_config(
    page_title="All-NSE Order Block & Live Trade Scanner",
    layout="wide",
)

ist = pytz.timezone("Asia/Kolkata")
now_ist = datetime.now(ist)
is_market_open = (
    now_ist.weekday() < 5
    and dt_time(9, 15) <= now_ist.time() <= dt_time(15, 30)
)

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    from utils.pick_ledger import record_picks as _ledger_record_picks
except Exception:
    _ledger_record_picks = None

try:
    from utils.auto_end_recorder import publish_page_picks
except Exception:
    publish_page_picks = None

NSE_EQUITY_CSV_URL = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
FALLBACK_NSE_UNIVERSE = [
    "RELIANCE", "TCS", "HDFCBANK", "ICICIBANK", "SBIN", "INFY", "HINDUNILVR",
    "ITC", "LT", "AXISBANK", "KOTAKBANK", "BHARTIARTL", "ASIANPAINT", "MARUTI",
    "SUNPHARMA", "TITAN", "BAJFINANCE", "ULTRACEMCO", "ONGC", "NTPC", "POWERGRID",
    "M&M", "ADANIENT", "ADANIPORTS", "COALINDIA", "JSWSTEEL", "TATASTEEL",
    "HINDALCO", "TECHM", "WIPRO", "HCLTECH", "BAJAJFINSV", "NESTLEIND", "CIPLA",
    "DRREDDY", "EICHERMOT", "DIVISLAB", "BPCL", "GRASIM", "APOLLOHOSP", "SBILIFE",
    "HDFCLIFE", "INDUSINDBK", "HEROMOTOCO", "BRITANNIA", "TATACONSUM", "HAL",
    "BEL", "IRFC", "RVNL", "PNB", "JIOFIN", "KALYANKJIL", "AMBER", "POWERINDIA",
    "TDPOWERSYS", "DCXINDIA", "MSTCLTD",
]


def _normalize_nse_symbol(raw_sym: str) -> str:
    clean = str(raw_sym).strip().upper()
    clean = clean.replace(".NS", "").strip()
    return clean


def _save_breakout_picks_to_ledger(
    picks: list[dict],
    module_label: str = "Multi-Stock Breakout Top 3",
) -> int:
    if not picks:
        return 0
    if callable(_ledger_record_picks):
        try:
            return int(_ledger_record_picks(module_label, picks))
        except Exception:
            pass

    ledger_dir = REPO_ROOT / "data_ledger"
    ledger_dir.mkdir(parents=True, exist_ok=True)
    ledger_file = ledger_dir / "pick_click_ledger.csv"
    cols = [
        "pick_id", "logged_at_ist", "session_date", "iso_week", "module",
        "symbol", "side", "entry_price", "stop_loss", "target_1", "target_2", "notes",
    ]

    ts_str = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")
    s_date = now_ist.strftime("%Y-%m-%d")
    i_week = f"{now_ist.isocalendar().year}-W{now_ist.isocalendar().week:02d}"
    bucket = now_ist.strftime("%Y-%m-%d %H:%M")

    existing = pd.read_csv(ledger_file) if ledger_file.exists() else pd.DataFrame(columns=cols)
    seen = set(existing["pick_id"].dropna().astype(str)) if not existing.empty else set()

    new_rows = []
    for p in picks:
        base_sym = _normalize_nse_symbol(p["symbol"])
        sym = f"{base_sym}.NS"
        side = str(p.get("side", "BUY")).upper()
        entry = float(p["entry"])
        pid = hashlib.sha1(
            f"{bucket}|{module_label}|{sym}|{side}|{entry:.4f}".encode("utf-8")
        ).hexdigest()[:12]
        if pid in seen:
            continue
        seen.add(pid)
        new_rows.append({
            "pick_id": pid,
            "logged_at_ist": ts_str,
            "session_date": s_date,
            "iso_week": i_week,
            "module": module_label,
            "symbol": sym,
            "side": side,
            "entry_price": round(entry, 2),
            "stop_loss": round(float(p["sl"]), 2),
            "target_1": round(float(p["t1"]), 2),
            "target_2": round(float(p["t2"]), 2),
            "notes": str(p.get("notes", "")),
        })

    if not new_rows:
        return 0

    out = pd.concat([existing, pd.DataFrame(new_rows)], ignore_index=True).drop_duplicates(
        subset=["pick_id"], keep="first"
    )
    out.to_csv(ledger_file, index=False)
    return len(new_rows)


@st.cache_data(ttl=3600)
def fetch_all_nse_equities() -> tuple[list[str], str]:
    """Fetches full NSE EQ series list dynamically, with safe fallback."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/csv,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Referer": "https://www.nseindia.com/",
    }
    try:
        resp = requests.get(NSE_EQUITY_CSV_URL, headers=headers, timeout=15)
        resp.raise_for_status()
        df_eq = pd.read_csv(StringIO(resp.text))
        df_eq.columns = [c.strip() for c in df_eq.columns]
        if "SYMBOL" in df_eq.columns:
            if "SERIES" in df_eq.columns:
                df_eq = df_eq[df_eq["SERIES"].astype(str).str.strip() == "EQ"]
            symbols = [
                _normalize_nse_symbol(s)
                for s in df_eq["SYMBOL"].dropna().astype(str).tolist()
                if _normalize_nse_symbol(s)
            ]
            symbols = sorted(list(dict.fromkeys(symbols)))
            if len(symbols) >= 100:
                return symbols, f"Live NSE EQUITY_L ({len(symbols)} EQ stocks)"
    except Exception:
        pass
    return FALLBACK_NSE_UNIVERSE, f"Fallback Universe ({len(FALLBACK_NSE_UNIVERSE)} stocks)"


def _extract_ticker_df(raw_df: pd.DataFrame, yf_symbol: str) -> pd.DataFrame | None:
    """Normalizes single or multi-ticker yf.download output for one symbol."""
    if raw_df is None or raw_df.empty:
        return None
    if isinstance(raw_df.columns, pd.MultiIndex):
        lvl0 = raw_df.columns.get_level_values(0)
        lvl1 = raw_df.columns.get_level_values(1)
        if yf_symbol in lvl0:
            sub = raw_df[yf_symbol].copy()
        elif yf_symbol in lvl1:
            sub = raw_df.xs(yf_symbol, axis=1, level=1).copy()
        else:
            return None
    else:
        sub = raw_df.copy()

    required = {"Open", "High", "Low", "Close", "Volume"}
    if not required.issubset(set(sub.columns)):
        return None
    sub = sub.dropna(subset=["Open", "High", "Low", "Close"]).copy()
    if len(sub) < 10:
        return None
    return sub


@st.cache_data(ttl=120)
def fetch_multi_stock_breakouts(
    symbols: tuple[str, ...],
    tf_choice: str,
    rr_mult: float,
    min_change_pct: float,
    min_vol_mult: float,
    batch_size: int = 150,
) -> tuple[pd.DataFrame, dict]:
    """Scans across all supplied NSE tickers in batched multithreaded chunks."""
    period_map = {"1d": "30d", "1h": "15d", "15m": "5d"}
    period = period_map.get(tf_choice, "30d")
    yf_map = {sym: f"{sym}.NS" for sym in symbols}
    yf_tickers = list(yf_map.values())

    scanned_results = []
    valid_frames = 0
    failed_batches = 0

    progress_bar = st.progress(0.0, text="Preparing batch scan across NSE...")
    total_batches = max(1, (len(yf_tickers) + batch_size - 1) // batch_size)

    for b_idx in range(total_batches):
        start_i = b_idx * batch_size
        end_i = min(start_i + batch_size, len(yf_tickers))
        chunk = yf_tickers[start_i:end_i]
        progress_bar.progress(
            (b_idx + 1) / total_batches,
            text=f"Scanning batch {b_idx + 1}/{total_batches} ({end_i}/{len(yf_tickers)} stocks)...",
        )
        try:
            batch_df = yf.download(
                tickers=chunk,
                period=period,
                interval=tf_choice,
                group_by="ticker",
                auto_adjust=True,
                threads=True,
                progress=False,
            )
        except Exception:
            failed_batches += 1
            continue

        for sym, yf_sym in yf_map.items():
            if yf_sym not in chunk:
                continue
            hist = _extract_ticker_df(batch_df, yf_sym)
            if hist is None:
                continue
            valid_frames += 1

            latest = hist.iloc[-1]
            prev = hist.iloc[-2]
            ltp = float(latest["Close"])
            prev_close = float(prev["Close"])
            if prev_close <= 0 or np.isnan(ltp) or np.isnan(prev_close):
                continue

            change_pct = ((ltp - prev_close) / prev_close) * 100.0
            avg_vol = float(hist["Volume"].iloc[:-1].mean())
            latest_vol = float(latest["Volume"]) if not np.isnan(latest["Volume"]) else 0.0
            vol_mult = (latest_vol / avg_vol) if avg_vol > 0 else 0.0

            hist["EMA_9"] = hist["Close"].ewm(span=9, adjust=False).mean()
            hist["EMA_21"] = hist["Close"].ewm(span=21, adjust=False).mean()
            hist["EMA_50"] = hist["Close"].ewm(span=50, adjust=False).mean()

            prior_high = (
                float(hist["High"].iloc[-11:-1].max())
                if len(hist) >= 11
                else float(hist["High"].iloc[:-1].max())
            )
            is_fresh_high = ltp >= prior_high

            if change_pct >= min_change_pct and vol_mult >= min_vol_mult:
                action = "BUY"
                stop_loss = round(ltp * 0.965, 2)
                risk = max(ltp - stop_loss, ltp * 0.005)
                target_1 = round(ltp + (risk * rr_mult), 2)
                target_2 = round(ltp + (risk * (rr_mult + 1.5)), 2)
                status = (
                    "🔥 Fresh Range Breakout + Volume Surge"
                    if is_fresh_high
                    else "⚡ Momentum + Volume Surge Setup"
                )
                scanned_results.append({
                    "Stock": sym,
                    "Action": action,
                    "LTP": round(ltp, 2),
                    "Change_%": round(change_pct, 2),
                    "Volume_Spurt": f"{round(vol_mult, 2)}x",
                    "Vol_Num": round(vol_mult, 2),
                    "Stop_Loss": stop_loss,
                    "Target_1": target_1,
                    "Target_2": target_2,
                    "Status": status,
                    "History": hist.tail(80),
                })

    progress_bar.empty()

    df = pd.DataFrame(scanned_results)
    if not df.empty:
        df = df.sort_values(by=["Change_%", "Vol_Num"], ascending=[False, False]).reset_index(drop=True)
        df = df.drop(columns=["Vol_Num"])

    diag = {
        "requested_tickers": len(symbols),
        "valid_price_frames": valid_frames,
        "matches_found": len(df),
        "failed_batches": failed_batches,
    }
    return df, diag


def _build_stock_chart(row: pd.Series, stock_name: str, timeframe: str) -> go.Figure | None:
    hist_df = row.get("History")
    if hist_df is None or hist_df.empty:
        return None

    fig = go.Figure()
    fig.add_trace(
        go.Candlestick(
            x=hist_df.index,
            open=hist_df["Open"],
            high=hist_df["High"],
            low=hist_df["Low"],
            close=hist_df["Close"],
            name="Price Action",
            increasing_line_color="#00E676",
            decreasing_line_color="#FF5252",
        )
    )
    if "EMA_9" in hist_df.columns:
        fig.add_trace(
            go.Scatter(
                x=hist_df.index,
                y=hist_df["EMA_9"],
                line=dict(color="#29B6F6", width=1.5),
                name="EMA 9",
            )
        )
    if "EMA_21" in hist_df.columns:
        fig.add_trace(
            go.Scatter(
                x=hist_df.index,
                y=hist_df["EMA_21"],
                line=dict(color="#FFA726", width=1.5),
                name="EMA 21",
            )
        )
    if len(hist_df) >= 5:
        recent_low = float(hist_df["Low"].iloc[-3])
        recent_high = float(hist_df["High"].iloc[-5])
        fig.add_hrect(
            y0=recent_high,
            y1=recent_low,
            fillcolor="rgba(0, 230, 118, 0.12)",
            layer="below",
            line_width=0,
            annotation_text="Recent Range Zone",
            annotation_position="bottom right",
        )
    fig.add_hline(
        y=row["Target_1"],
        line_dash="dash",
        line_color="#00E676",
        annotation_text=f"Target 1: ₹{row['Target_1']}",
    )
    fig.add_hline(
        y=row["Stop_Loss"],
        line_dash="dash",
        line_color="#FF5252",
        annotation_text=f"Stop Loss: ₹{row['Stop_Loss']}",
    )
    fig.update_layout(
        title=f"Breakout Analysis — {stock_name} ({timeframe})",
        yaxis_title="Price (INR ₹)",
        template="plotly_dark",
        height=420,
        xaxis_rangeslider_visible=False,
    )
    return fig


st.title("🌐 All-NSE Institutional Signal Scanner (Full Market Mode)")
st.markdown(
    "Scans NSE equities across all sectors for momentum, volume surges, "
    "and price structure—without hardcoded single-stock fallbacks."
)

session_txt = (
    "🟢 Live NSE Session (9:15 AM – 3:30 PM IST)"
    if is_market_open
    else "🟡 Pre-Market / Market Closed"
)
st.caption(f"{session_txt} • Synced: **{now_ist.strftime('%d %b %Y, %I:%M:%S %p IST')}**")

# Sidebar & Page Controls
st.sidebar.header("⚙️ Scanner Settings")
selected_timeframe = st.sidebar.selectbox("Select Timeframe", ["1d", "1h", "15m"])
rr_ratio = st.sidebar.selectbox("Risk-to-Reward Ratio (Target 1)", [2.0, 1.0, 3.0])
signal_filter = st.sidebar.radio("Filter Signals", ["ALL", "BUY ONLY"])

st.sidebar.subheader("📊 Breakout Thresholds")
min_change_pct = st.sidebar.slider("Min % Move (Latest Bar)", 0.1, 10.0, 0.5, 0.1)
min_vol_mult = st.sidebar.slider("Min Volume Multiple", 0.5, 5.0, 1.15, 0.05)

universe_mode = st.sidebar.radio(
    "Stock Universe Source",
    ["All NSE EQ Stocks (No Limit)", "Top Liquid + Sector Mix (Fast)", "Custom Symbols"],
)

custom_text = ""
max_scan_cap = 2500
if universe_mode == "Custom Symbols":
    custom_text = st.sidebar.text_area(
        "Enter NSE Symbols (comma/newline separated)",
        value="RELIANCE, TCS, HDFCBANK, INFY, HAL, BEL, IRFC, RVNL, PNB, KALYANKJIL",
        height=110,
    )
elif universe_mode == "All NSE EQ Stocks (No Limit)":
    max_scan_cap = st.sidebar.slider("Max Stocks Per Run", 100, 2500, 600, 100)

if st.sidebar.button("🚀 Run Full Live NSE Market Scan"):
    st.cache_data.clear()
    st.success("Cache cleared! Running fresh multi-stock NSE scan.")

# Resolve Universe
if universe_mode == "Custom Symbols":
    raw_items = custom_text.replace("\n", ",").split(",")
    active_symbols = sorted(
        list(dict.fromkeys([_normalize_nse_symbol(x) for x in raw_items if _normalize_nse_symbol(x)]))
    )
    universe_source_label = f"Custom List ({len(active_symbols)} stocks)"
elif universe_mode == "Top Liquid + Sector Mix (Fast)":
    active_symbols = sorted(list(dict.fromkeys([_normalize_nse_symbol(s) for s in FALLBACK_NSE_UNIVERSE])))
    universe_source_label = f"Curated Sector Mix ({len(active_symbols)} stocks)"
else:
    all_nse, src_txt = fetch_all_nse_equities()
    active_symbols = all_nse[:max_scan_cap]
    universe_source_label = f"{src_txt} • Scanning first {len(active_symbols)}"

st.info(f"📋 **Active Universe:** {universe_source_label}")

# Execute Scan
with st.spinner("Scanning NSE tickers for breakout momentum and volume surges..."):
    df_breakouts, scan_diag = fetch_multi_stock_breakouts(
        tuple(active_symbols),
        selected_timeframe,
        float(rr_ratio),
        float(min_change_pct),
        float(min_vol_mult),
    )

d1, d2, d3, d4 = st.columns(4)
d1.metric("Universe Queried", scan_diag["requested_tickers"])
d2.metric("Valid Data Frames", scan_diag["valid_price_frames"])
d3.metric("Breakout Matches", scan_diag["matches_found"])
d4.metric("Failed Batches", scan_diag["failed_batches"])

if df_breakouts.empty:
    st.warning(
        "No stocks matched the current % move and volume thresholds. "
        "Try lowering 'Min % Move' or 'Min Volume Multiple' in the sidebar, "
        "or switch timeframes (`1d` / `1h` / `15m`)."
    )
    df_shown = pd.DataFrame(
        columns=["Stock", "Action", "LTP", "Change_%", "Volume_Spurt", "Stop_Loss", "Target_1", "Target_2", "Status", "History"]
    )
else:
    if signal_filter == "BUY ONLY":
        df_shown = df_breakouts[df_breakouts["Action"] == "BUY"].reset_index(drop=True)
    else:
        df_shown = df_breakouts.reset_index(drop=True)

top3_breakouts = df_shown.head(3)
breakout_payload = [
    {
        "symbol": r["Stock"],
        "side": str(r.get("Action", "BUY")),
        "entry": float(r["LTP"]),
        "sl": float(r["Stop_Loss"]),
        "t1": float(r["Target_1"]),
        "t2": float(r["Target_2"]),
        "notes": f"{selected_timeframe} | Vol {r['Volume_Spurt']} | +{r['Change_%']}%",
    }
    for _, r in top3_breakouts.iterrows()
]

st.session_state.setdefault("live_scanner_picks", {})["Multi-Stock Breakout Top 3"] = breakout_payload

if breakout_payload and st.button("📌 Log Top 3 Breakout Picks to History Ledger", type="primary"):
    saved_b = _save_breakout_picks_to_ledger(breakout_payload, "Multi-Stock Breakout Top 3")
    st.success(f"Recorded {saved_b} Top 3 breakout pick(s) to history ledger.")

st.markdown(f"### 🚀 Scan Results ({len(df_shown)} Active Setups Found)")
selected_idx = 0

if not df_shown.empty:
    st.caption("👆 Click any row in the table below to pop down its signal card and breakout chart.")
    table_event = st.dataframe(
        df_shown.drop(columns=["History"]),
        use_container_width=True,
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key="breakout_results_table",
    )
    selected_rows = []
    if hasattr(table_event, "selection") and getattr(table_event.selection, "rows", None):
        selected_rows = table_event.selection.rows
    elif isinstance(table_event, dict):
        selected_rows = table_event.get("selection", {}).get("rows", [])

    if selected_rows and 0 <= selected_rows[0] < len(df_shown):
        selected_idx = int(selected_rows[0])

    selected_row = df_shown.iloc[selected_idx]
    stock_name = selected_row["Stock"]

    st.markdown("---")
    st.subheader("🎯 Selected Stock Setup & Chart")
    st.markdown(f"### 🟢 {stock_name} (+{selected_row['Change_%']}%) — Action: {selected_row['Action']}")

    col1, col2, col3, col4 = st.columns(4)
    col1.metric("LTP & Vol", f"₹{selected_row['LTP']:,.2f}", selected_row["Volume_Spurt"])
    col2.metric("Stop Loss", f"₹{selected_row['Stop_Loss']:,.2f}", "Protected Risk")
    col3.metric("Target 1", f"₹{selected_row['Target_1']:,.2f}", "Primary Profit")
    col4.metric("Target 2", f"₹{selected_row['Target_2']:,.2f}", "Extended Target")

    st.info(f"💡 **Status / Setup:** {selected_row['Status']}")

    chart_fig = _build_stock_chart(selected_row, stock_name, selected_timeframe)
    if chart_fig is not None:
        st.plotly_chart(chart_fig, use_container_width=True)

st.markdown("---")
if callable(publish_page_picks):
    _page_picks = breakout_payload if breakout_payload else None
    publish_page_picks("09_Multi_Stock_Breakout_Scanner", _page_picks)
