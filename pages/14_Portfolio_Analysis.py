import datetime
import io
import json
from pathlib import Path
import re

import pandas as pd
import plotly.express as px
import streamlit as st
from utils.market_helpers import batch_download_ohlcv, extract_ticker_df

# Page Configuration
st.set_page_config(
    page_title="Zerodha Portfolio & Technical Analysis Agent", layout="wide"
)

SAVED_HOLDINGS_PATH = Path(__file__).resolve().parent.parent / "data" / "portfolio_holdings.csv"

st.title("Zerodha Portfolio Trend & Action Agent")
st.markdown(
    "Sync your **Zerodha Kite Web** holdings for free (`Ctrl+A → Ctrl+C` or 1-click bookmarklet) "
    "or upload a Console export to track live P&L, allocation, and technical signals."
)

# ---------------------------------------------------------
# 1. LIVE REFRESH CONTROL PANEL
# ---------------------------------------------------------
col_r1, col_r2 = st.columns([4, 1])
with col_r2:
    if st.button("🔄 Refresh Portfolio LTP", use_container_width=True):
        st.cache_data.clear()
        st.toast("Clearing cache and fetching live market LTP for portfolio...")
        st.rerun()


def _clean_number(val) -> float | None:
    """Parse formatted numbers like '₹1,234.50', '-6.94%', '+545.40' to float."""
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    s = str(val).strip()
    if not s or s in {"-", "—", "N/A", "nan", "None"}:
        return None
    s = s.replace("₹", "").replace(",", "").replace("%", "").replace("+", "").strip()
    # Handle unicode minus
    s = s.replace("−", "-")
    try:
        return float(s)
    except ValueError:
        return None


def standardize_holdings_df(df: pd.DataFrame) -> pd.DataFrame:
    """Normalize uploaded/parsed holdings columns to a standard schema."""
    if df is None or df.empty:
        return pd.DataFrame()

    col_map = {}
    for col in df.columns:
        c = str(col).strip().lower()
        if c in {"instrument", "symbol", "tradingsymbol", "stock", "ticker"}:
            col_map[col] = "Instrument"
        elif c in {"qty.", "qty", "quantity", "net qty"}:
            col_map[col] = "Qty."
        elif c in {"avg. cost", "avg cost", "average_price", "avg price", "buy price"}:
            col_map[col] = "Avg. cost"
        elif c in {"ltp", "last_price", "last price", "close"}:
            col_map[col] = "LTP"
        elif c in {"invested", "invested val", "investment"}:
            col_map[col] = "Invested"
        elif c in {"cur. val", "cur val", "current value", "cur. value"}:
            col_map[col] = "Cur. val"
        elif c in {"p&l", "pnl", "profit/loss", "net p&l"}:
            col_map[col] = "P&L"
        elif c in {"net chg.", "net chg", "net chg %", "pnl %"}:
            col_map[col] = "Net chg."

    out = df.rename(columns=col_map).copy()
    if "Instrument" not in out.columns:
        return pd.DataFrame()

    out["Instrument"] = (
        out["Instrument"]
        .astype(str)
        .str.strip()
        .str.upper()
        .str.replace(r"^(NSE:|BSE:)", "", regex=True)
        .str.replace(r"\.(NS|BO)$", "", regex=True)
    )
    out = out[out["Instrument"].str.match(r"^[A-Z0-9][A-Z0-9&-]{0,24}$", na=False)].copy()
    if out.empty:
        return pd.DataFrame()

    for num_col in ["Qty.", "Avg. cost", "LTP", "Invested", "Cur. val", "P&L"]:
        if num_col in out.columns:
            out[num_col] = out[num_col].apply(_clean_number)
        else:
            out[num_col] = None

    out["Qty."] = pd.to_numeric(out["Qty."], errors="coerce").fillna(0)
    out["Avg. cost"] = pd.to_numeric(out["Avg. cost"], errors="coerce").fillna(0.0)
    out["LTP"] = pd.to_numeric(out["LTP"], errors="coerce")

    # Derive Invested if missing
    missing_inv = out["Invested"].isna() | (out["Invested"] == 0)
    out.loc[missing_inv, "Invested"] = (
        out.loc[missing_inv, "Qty."] * out.loc[missing_inv, "Avg. cost"]
    ).round(2)

    # Derive Cur. val / P&L if LTP is present
    has_ltp = out["LTP"].notna() & (out["LTP"] > 0)
    out.loc[has_ltp, "Cur. val"] = (out.loc[has_ltp, "Qty."] * out.loc[has_ltp, "LTP"]).round(2)
    out.loc[has_ltp, "P&L"] = (out.loc[has_ltp, "Cur. val"] - out.loc[has_ltp, "Invested"]).round(2)

    if "Net chg." not in out.columns:
        out["Net chg."] = None

    keep_cols = ["Instrument", "Qty.", "Avg. cost", "LTP", "Invested", "Cur. val", "P&L", "Net chg."]
    return out[keep_cols].reset_index(drop=True)


def parse_kite_holdings_text(raw_text: str) -> pd.DataFrame:
    """Parse Kite Web holdings from JSON (bookmarklet), TSV/CSV, or Ctrl+A Ctrl+C text."""
    text = (raw_text or "").strip()
    if not text:
        return pd.DataFrame()

    # 1. JSON array (e.g. from bookmarklet)
    if text.startswith("[") or text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                data = data.get("data") or data.get("holdings") or [data]
            if isinstance(data, list) and data:
                return standardize_holdings_df(pd.DataFrame(data))
        except Exception:
            pass

    # 2. Tab-separated or Comma-separated table with header
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for sep in ["\t", ","]:
        header_idx = next(
            (i for i, ln in enumerate(lines) if "instrument" in ln.lower() and ("qty" in ln.lower() or "avg" in ln.lower())),
            None,
        )
        if header_idx is not None:
            try:
                df_sep = pd.read_csv(io.StringIO("\n".join(lines[header_idx:])), sep=sep)
                std = standardize_holdings_df(df_sep)
                if not std.empty:
                    return std
            except Exception:
                pass

    # 3. Fallback: Kite Web Ctrl+A -> Ctrl+C multi-line or space-separated text
    ignore_tokens = {
        "HOLDINGS", "EQUITY", "ALL", "MUTUAL", "FUNDS", "INVESTED", "CURRENT",
        "VALUE", "TOTAL", "DAY", "P&L", "INSTRUMENT", "QTY", "AVG", "COST",
        "LTP", "CUR", "VAL", "NET", "CHG", "AUTHORISE", "VIEW", "ANALYTICS",
        "DOWNLOAD", "SEARCH", "CNC", "T1", "NSE", "BSE", "MIS", "NRML", "HOLDING",
    }
    rows = []
    i = 0
    num_re = re.compile(r"^[+-−]?₹?[\d,]+(?:\.\d+)?%?$")
    sym_re = re.compile(r"^[A-Z][A-Z0-9&-]{1,19}$")

    while i < len(lines):
        # Case A: Single line with whitespace-separated columns: SYMBOL QTY AVG LTP ...
        parts = lines[i].split()
        if len(parts) >= 4 and sym_re.match(parts[0].upper()) and parts[0].upper() not in ignore_tokens:
            nums = [_clean_number(p) for p in parts[1:] if num_re.match(p)]
            if len(nums) >= 2:
                rows.append({
                    "Instrument": parts[0].upper(),
                    "Qty.": nums[0],
                    "Avg. cost": nums[1],
                    "LTP": nums[2] if len(nums) >= 3 else None,
                })
                i += 1
                continue

        # Case B: Symbol alone on a line, followed by numeric lines
        token = lines[i].strip().upper()
        if sym_re.match(token) and token not in ignore_tokens:
            nums = []
            j = i + 1
            while j < len(lines) and j <= i + 10:
                nxt = lines[j].strip()
                if sym_re.match(nxt.upper()) and nxt.upper() not in ignore_tokens and len(nums) >= 2:
                    break
                if num_re.match(nxt):
                    val = _clean_number(nxt)
                    if val is not None:
                        nums.append(val)
                j += 1
            if len(nums) >= 2:
                rows.append({
                    "Instrument": token,
                    "Qty.": nums[0],
                    "Avg. cost": nums[1],
                    "LTP": nums[2] if len(nums) >= 3 else None,
                })
                i = j
                continue
        i += 1

    return standardize_holdings_df(pd.DataFrame(rows)) if rows else pd.DataFrame()


def save_holdings_locally(df: pd.DataFrame) -> None:
    """Persist standardized holdings to local CSV for reuse across sessions."""
    SAVED_HOLDINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(SAVED_HOLDINGS_PATH, index=False)


# ---------------------------------------------------------
# 2. FREE KITE WEB SYNC & SIDEBAR CONTROLS
# ---------------------------------------------------------
KITE_BOOKMARKLET = (
    "javascript:(function(){const r=[];document.querySelectorAll('table tbody tr').forEach(tr=>{"
    "const c=[...tr.querySelectorAll('td')].map(td=>td.innerText.replace(/\\n+/g,' ').trim());"
    "if(c.length>=4)r.push({Instrument:c[0].split(' ')[0],'Qty.':c[1],'Avg. cost':c[2],LTP:c[3]});"
    "});if(!r.length){alert('No holdings table found on this page.');return;}"
    "const j=JSON.stringify(r);navigator.clipboard.writeText(j).then(()=>alert('Copied '+r.length+' holdings! Paste into Streamlit.'),"
    "()=>prompt('Copy holdings JSON:',j));})();"
)

with st.expander("📋 Sync Free from Kite Web (Ctrl+A → Ctrl+C or 1-Click Bookmarklet — ₹0 Cost)", expanded=False):
    st.caption(
        "Open **kite.zerodha.com/holdings** in your browser → press **Ctrl+A, Ctrl+C** → paste below and click **Apply & Save**."
    )
    pasted_holdings_text = st.text_area(
        "Paste Kite Web Holdings here",
        value=st.session_state.get("pasted_kite_holdings_text", ""),
        height=120,
        placeholder="Paste copied text from kite.zerodha.com/holdings (or JSON from the bookmarklet)...",
        key="kite_holdings_paste_box",
    )
    b_col1, b_col2 = st.columns(2)
    with b_col1:
        if st.button("✅ Apply & Save Kite Holdings", type="primary", use_container_width=True):
            parsed = parse_kite_holdings_text(pasted_holdings_text)
            if parsed.empty:
                st.error("Could not detect holdings rows. Make sure you copied the holdings table from kite.zerodha.com/holdings.")
            else:
                save_holdings_locally(parsed)
                st.session_state["pasted_kite_holdings_text"] = pasted_holdings_text
                st.success(f"Saved {len(parsed)} holdings locally! Live LTPs will refresh automatically.")
                st.rerun()
    with b_col2:
        if st.button("🗑️ Clear Saved Holdings", use_container_width=True):
            if SAVED_HOLDINGS_PATH.exists():
                SAVED_HOLDINGS_PATH.unlink()
            st.session_state["pasted_kite_holdings_text"] = ""
            st.toast("Cleared saved holdings.")
            st.rerun()

    st.markdown("**Optional 1-Click Chrome Bookmarklet** (create a bookmark with this as the URL, click it on `kite.zerodha.com/holdings`):")
    st.code(KITE_BOOKMARKLET, language="javascript")

# Sidebar Controls & Technical Thresholds
st.sidebar.header("⚙️ Portfolio & Technical Rules")
uploaded_holdings = st.sidebar.file_uploader(
    "Upload Zerodha Holdings (.xlsx or .csv)", type=["xlsx", "csv"]
)

st.sidebar.markdown("---")
st.sidebar.subheader("Technical Signal Thresholds")
rsi_sell = st.sidebar.slider(
    "RSI Overbought (Sell Limit)", min_value=50, max_value=90, value=70
)
rsi_buy = st.sidebar.slider(
    "RSI Oversold (Dip Limit)", min_value=10, max_value=50, value=30
)

fast_ema = st.sidebar.selectbox("Fast EMA Period", [9, 20, 50], index=1)
slow_ema = st.sidebar.selectbox("Slow EMA Period", [21, 50, 200], index=1)

# Date Range Filter
st.sidebar.markdown("---")
today = datetime.date.today()
date_col1, date_col2 = st.sidebar.columns(2)
start_date = date_col1.date_input(
    "Analysis Start Date", today - datetime.timedelta(days=180)
)
end_date = date_col2.date_input("Analysis End Date", today)

if start_date >= end_date:
    st.sidebar.error("Start Date must be before End Date.")

st.markdown("---")


@st.cache_data(ttl=60)
def load_portfolio_data(file_obj, saved_mtime: float) -> tuple[pd.DataFrame, str]:
    """Loads holdings from upload, saved local file, or sample fallback."""
    if file_obj is not None:
        try:
            if file_obj.name.endswith(".csv"):
                df = pd.read_csv(file_obj)
            else:
                df = pd.read_excel(file_obj)
            std = standardize_holdings_df(df)
            if not std.empty:
                save_holdings_locally(std)
                return std, f"Uploaded File ({file_obj.name})"
        except Exception as e:
            st.error(f"Error reading holdings file: {e}")

    if SAVED_HOLDINGS_PATH.exists():
        try:
            df_saved = pd.read_csv(SAVED_HOLDINGS_PATH)
            std_saved = standardize_holdings_df(df_saved)
            if not std_saved.empty:
                return std_saved, "Saved Kite Web Holdings"
        except Exception as e:
            st.warning(f"Could not read saved holdings: {e}")

    sample_data = [
        {"Instrument": "MPHASIS", "Qty.": 100, "Avg. cost": 2606.06, "LTP": 2425.20, "Invested": 260606.00, "Cur. val": 242520.00, "P&L": -18086.00, "Net chg.": "-6.94%"},
        {"Instrument": "DATAPATTNS", "Qty.": 21, "Avg. cost": 4211.60, "LTP": 4244.50, "Invested": 88443.60, "Cur. val": 89134.50, "P&L": 690.90, "Net chg.": "+0.78%"},
        {"Instrument": "KEI", "Qty.": 4, "Avg. cost": 5004.50, "LTP": 4121.75, "Invested": 20018.00, "Cur. val": 16487.00, "P&L": -3531.00, "Net chg.": "-17.64%"},
        {"Instrument": "HDFCBANK", "Qty.": 14, "Avg. cost": 761.34, "LTP": 800.30, "Invested": 10658.80, "Cur. val": 11204.20, "P&L": 545.40, "Net chg.": "+5.12%"},
        {"Instrument": "HINDALCO", "Qty.": 10, "Avg. cost": 1011.90, "LTP": 947.30, "Invested": 10119.05, "Cur. val": 9473.00, "P&L": -646.05, "Net chg.": "-6.38%"},
        {"Instrument": "SUNPHARMA", "Qty.": 4, "Avg. cost": 1670.80, "LTP": 1886.10, "Invested": 6683.20, "Cur. val": 7544.40, "P&L": 861.20, "Net chg.": "+12.89%"},
    ]
    return pd.DataFrame(sample_data), "Sample Portfolio (Demo)"


@st.cache_data(ttl=60, show_spinner=False)
def fetch_live_ltps(symbols: tuple[str, ...]) -> dict[str, float]:
    """Fetch latest NSE close/LTP for each symbol via yfinance (free)."""
    if not symbols:
        return {}
    ns_syms = [f"{s}.NS" for s in symbols]
    raw = batch_download_ohlcv(ns_syms, period="5d", interval="1d")
    ltp_map: dict[str, float] = {}
    for sym in symbols:
        df_sym = extract_ticker_df(raw, f"{sym}.NS")
        if not df_sym.empty and "Close" in df_sym.columns:
            closes = df_sym["Close"].dropna()
            if not closes.empty:
                ltp_map[sym] = round(float(closes.iloc[-1]), 2)
    return ltp_map


@st.cache_data(ttl=60, show_spinner=False)
def fetch_portfolio_history(
    symbols: tuple[str, ...], start_dt: datetime.date, end_dt: datetime.date
) -> pd.DataFrame:
    """Download historical OHLCV for the selected date range (end_dt inclusive)."""
    if not symbols or start_dt >= end_dt:
        return pd.DataFrame()
    ns_syms = [f"{s}.NS" for s in symbols]
    return batch_download_ohlcv(
        ns_syms,
        interval="1d",
        start=start_dt,
        end=end_dt + datetime.timedelta(days=1),
    )


def compute_rsi(series: pd.Series, period: int = 14) -> float | None:
    """Compute latest RSI value for a price series."""
    if len(series) < period + 1:
        return None
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss.replace(0, pd.NA)
    rsi = 100 - (100 / (1 + rs))
    val = rsi.iloc[-1]
    return round(float(val), 2) if pd.notna(val) else None


saved_mtime = SAVED_HOLDINGS_PATH.stat().st_mtime if SAVED_HOLDINGS_PATH.exists() else 0.0
df_holdings, data_source = load_portfolio_data(uploaded_holdings, saved_mtime)

if not df_holdings.empty:
    tickers = tuple(dict.fromkeys(df_holdings["Instrument"].astype(str).str.strip().tolist()))

    # Refresh live LTP & recalculate Cur. val / P&L / Net chg.
    try:
        live_ltps = fetch_live_ltps(tickers)
    except Exception:
        live_ltps = {}

    if live_ltps:
        for idx, row in df_holdings.iterrows():
            sym = str(row["Instrument"]).strip()
            if sym in live_ltps:
                ltp = live_ltps[sym]
                qty = float(row["Qty."])
                invested = float(row["Invested"])
                cur_val = round(qty * ltp, 2)
                pnl = round(cur_val - invested, 2)
                pct = (pnl / invested * 100) if invested > 0 else 0.0
                df_holdings.at[idx, "LTP"] = ltp
                df_holdings.at[idx, "Cur. val"] = cur_val
                df_holdings.at[idx, "P&L"] = pnl
                df_holdings.at[idx, "Net chg."] = f"{pct:+.2f}%"

    if data_source == "Sample Portfolio (Demo)":
        st.info("Showing **Sample Portfolio**. Expand **Sync Free from Kite Web** above to load your real holdings.")
    else:
        st.caption(f"Source: **{data_source}** • Live LTPs updated via NSE/Yahoo Finance • Analysis Window: **{start_date} → {end_date}**")

    # Summary Metrics
    total_invested = float(df_holdings["Invested"].sum()) if "Invested" in df_holdings.columns else 0.0
    total_current = float(df_holdings["Cur. val"].sum()) if "Cur. val" in df_holdings.columns else 0.0
    total_pnl = total_current - total_invested
    pnl_pct = (total_pnl / total_invested * 100) if total_invested > 0 else 0.0

    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Total Investment", f"₹{total_invested:,.2f}")
    col2.metric("Current Value", f"₹{total_current:,.2f}")
    col3.metric("Total P&L", f"₹{total_pnl:,.2f}", f"{pnl_pct:.2f}%")
    col4.metric("Total Holdings", len(df_holdings))

    st.markdown("---")

    # Fetch historical OHLCV for selected date range
    try:
        raw_hist = fetch_portfolio_history(tickers, start_date, end_date)
    except Exception as e:
        raw_hist = pd.DataFrame()
        st.warning(f"Failed to fetch portfolio history: {e}")

    # Tabs for Portfolio Insights
    tab1, tab2, tab3 = st.tabs([
        "📋 Holdings & Performance",
        "📊 Asset Allocation & P&L Chart",
        "⚡ Technical Action Scanner",
    ])

    with tab1:
        st.subheader("Zerodha Portfolio Holdings Feed")
        st.dataframe(df_holdings, use_container_width=True)

    with tab2:
        st.subheader("Portfolio Allocation & P&L Breakdown")
        c_chart1, c_chart2 = st.columns(2)
        with c_chart1:
            if "Instrument" in df_holdings.columns and "Cur. val" in df_holdings.columns:
                fig_pie = px.pie(
                    df_holdings,
                    names="Instrument",
                    values="Cur. val",
                    title="Current Value Distribution by Stock",
                    template="plotly_dark",
                )
                st.plotly_chart(fig_pie, use_container_width=True)
        with c_chart2:
            if "Instrument" in df_holdings.columns and "P&L" in df_holdings.columns:
                fig_pnl = px.bar(
                    df_holdings,
                    x="Instrument",
                    y="P&L",
                    color="P&L",
                    color_continuous_scale=["#ef4444", "#22c55e"],
                    title="Unrealized P&L by Stock (₹)",
                    template="plotly_dark",
                )
                st.plotly_chart(fig_pnl, use_container_width=True)

        # Normalized performance chart over selected start_date -> end_date
        norm_series = {}
        for ticker in tickers:
            hist = extract_ticker_df(raw_hist, f"{ticker}.NS")
            if not hist.empty and "Close" in hist.columns:
                closes = hist["Close"].dropna()
                if len(closes) >= 2 and closes.iloc[0] > 0:
                    norm_series[ticker] = ((closes / closes.iloc[0]) - 1.0) * 100.0
        if norm_series:
            df_norm = pd.DataFrame(norm_series)
            fig_trend = px.line(
                df_norm,
                title=f"Stock Return (%) from {start_date} to {end_date}",
                labels={"value": "Return (%)", "index": "Date", "variable": "Stock"},
                template="plotly_dark",
            )
            st.plotly_chart(fig_trend, use_container_width=True)

    with tab3:
        st.subheader("Technical Action Signals (RSI & EMAs)")
        st.markdown(
            f"Screening portfolio equities from **{start_date}** to **{end_date}** "
            f"(Fast EMA `{fast_ema}`, Slow EMA `{slow_ema}`, RSI Buy `< {rsi_buy}`, Sell `> {rsi_sell}`)."
        )

        signal_rows = []
        for ticker in tickers:
            try:
                hist = extract_ticker_df(raw_hist, f"{ticker}.NS")
                if not hist.empty and "Close" in hist.columns:
                    closes = hist["Close"].dropna()
                    if closes.empty:
                        continue
                    ltp = float(closes.iloc[-1])
                    start_px = float(closes.iloc[0])
                    period_chg = ((ltp - start_px) / start_px * 100.0) if start_px > 0 else 0.0
                    ema_fast = float(closes.ewm(span=fast_ema, adjust=False).mean().iloc[-1])
                    ema_slow = float(closes.ewm(span=slow_ema, adjust=False).mean().iloc[-1])
                    rsi_val = compute_rsi(closes)

                    if rsi_val is not None and rsi_val >= rsi_sell:
                        action = "🔴 OVERBOUGHT / BOOK PROFIT"
                    elif rsi_val is not None and rsi_val <= rsi_buy:
                        action = "🟢 OVERSOLD / DIP BUY"
                    elif ltp > ema_fast and ema_fast >= ema_slow:
                        action = "🚀 HOLD / BULLISH TREND"
                    elif ltp > ema_fast:
                        action = "📈 RECOVERING / ABOVE FAST EMA"
                    else:
                        action = "⚠️ WATCH / PULLBACK"

                    signal_rows.append({
                        "Instrument": ticker,
                        "End LTP": round(ltp, 2),
                        "Period Chg %": f"{period_chg:+.2f}%",
                        "RSI (14)": rsi_val if rsi_val is not None else "N/A",
                        f"EMA_{fast_ema}": round(ema_fast, 2),
                        f"EMA_{slow_ema}": round(ema_slow, 2),
                        "Signal": action,
                    })
            except Exception:
                continue

        if signal_rows:
            st.dataframe(pd.DataFrame(signal_rows), use_container_width=True)
        else:
            st.warning("Could not fetch technical indicators for the selected date range.")
else:
    st.warning("No portfolio data found. Paste from Kite Web or upload your Zerodha holdings.")
