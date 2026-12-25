from datetime import datetime, timedelta
import re
import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st
import yfinance as yf

# --- PAGE CONFIGURATION ---
st.set_page_config(
    page_title="Institutional Trading Terminal - Advanced Analytics",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Custom Styling for Dark Professional Look & Metric Cards
st.markdown(
    """
    <style>
    .main { background-color: #0e1117; color: #c9d1d9; }
    .stSidebar { background-color: #161b22; }
    .metric-card { background-color: #161b22; padding: 12px 15px; border-radius: 8px; border: 1px solid #30363d; margin-bottom: 10px; }
    </style>
    """,
    unsafe_allow_html=True,
)

st.title("⚡ Professional Institutional Trading Terminal: SMC, FVG & Multi-Indicator Suite")

# --- COMPREHENSIVE INDIAN STOCK, INDEX & OPTION UNIVERSE ---
ALL_STOCKS = {
    "NIFTY 50 - Index (^NSEI)": "^NSEI",
    "BANK NIFTY - Index (^NSEBANK)": "^NSEBANK",
    "FINNIFTY - Financial Services Index (^CNXFIN)": "^CNXFIN",
    "INDIA VIX - Volatility Index (^INDIAVIX)": "^INDIAVIX",
    "NIFTY IT - Index (^CNXIT)": "^CNXIT",
    "RELIANCE - Reliance Industries Ltd": "RELIANCE.NS",
    "TCS - Tata Consultancy Services Ltd": "TCS.NS",
    "HDFCBANK - HDFC Bank Ltd": "HDFCBANK.NS",
    "INFY - Infosys Ltd": "INFY.NS",
    "ICICIBANK - ICICI Bank Ltd": "ICICIBANK.NS",
    "SBIN - State Bank of India": "SBIN.NS",
    "BHARTIARTL - Bharti Airtel Ltd": "BHARTIARTL.NS",
    "ITC - ITC Ltd": "ITC.NS",
    "KOTAKBANK - Kotak Mahindra Bank Ltd": "KOTAKBANK.NS",
    "LT - Larsen & Toubro Ltd": "LT.NS",
    "AXISBANK - Axis Bank Ltd": "AXISBANK.NS",
    "HINDUNILVR - Hindustan Unilever Ltd": "HINDUNILVR.NS",
    "BAJFINANCE - Bajaj Finance Ltd": "BAJFINANCE.NS",
    "MARUTI - Maruti Suzuki India Ltd": "MARUTI.NS",
    "TATAMOTORS - Tata Motors Ltd": "TATAMOTORS.NS",
    "SUNPHARMA - Sun Pharmaceutical Industries": "SUNPHARMA.NS",
    "TITAN - Titan Company Ltd": "TITAN.NS",
    "NTPC - NTPC Ltd": "NTPC.NS",
    "ONGC - Oil & Natural Gas Corporation": "ONGC.NS",
    "TATASTEEL - Tata Steel Ltd": "TATASTEEL.NS",
    "HEG - HEG Ltd": "HEG.NS",
    "TATAPOWER - Tata Power Co Ltd": "TATAPOWER.NS",
    "ZOMATO - Zomato Ltd": "ZOMATO.NS",
    "SUZLON - Suzlon Energy Ltd": "SUZLON.NS",
    "IRCTC - IRCTC Ltd": "IRCTC.NS",
    "WIPRO - Wipro Ltd": "WIPRO.NS",
    "BAJAJFINSV - Bajaj Finserv Ltd": "BAJAJFINSV.NS",
    "ASIANPAINT - Asian Paints Ltd": "ASIANPAINT.NS",
    "ADANIENT - Adani Enterprises Ltd": "ADANIENT.NS",
    "ADANIPORTS - Adani Ports & SEZ Ltd": "ADANIPORTS.NS",
    "POWERGRID - Power Grid Corp": "POWERGRID.NS",
    "JSWSTEEL - JSW Steel Ltd": "JSWSTEEL.NS",
    "GRASIM - Grasim Industries Ltd": "GRASIM.NS",
    "HINDALCO - Hindalco Industries Ltd": "HINDALCO.NS",
    "TECHM - Tech Mahindra Ltd": "TECHM.NS",
    "NESTLEIND - Nestle India Ltd": "NESTLEIND.NS",
    "CIPLA - Cipla Ltd": "CIPLA.NS",
    "DRREDDY - Dr. Reddy's Laboratories": "DRREDDY.NS",
    "SBILIFE - SBI Life Insurance Co Ltd": "SBILIFE.NS",
    "BPCL - Bharat Petroleum Corp Ltd": "BPCL.NS",
    "EICHERMOT - Eicher Motors Ltd": "EICHERMOT.NS",
    "TATACONSUM - Tata Consumer Products": "TATACONSUM.NS",
    "DIVISLAB - Divi's Laboratories Ltd": "DIVISLAB.NS",
    "APOLLOHOSP - Apollo Hospitals Enterprise": "APOLLOHOSP.NS",
    "HEROMOTOCO - Hero MotoCorp Ltd": "HEROMOTOCO.NS",
    "INDUSINDBK - IndusInd Bank Ltd": "INDUSINDBK.NS",
    "HDFCLIFE - HDFC Life Insurance": "HDFCLIFE.NS",
    "BRITANNIA - Britannia Industries Ltd": "BRITANNIA.NS",
    "SHRIRAMFIN - Shriram Finance Ltd": "SHRIRAMFIN.NS",
    "LTIM - LTIMindtree Ltd": "LTIM.NS",
    "TRENT - Trent Ltd": "TRENT.NS",
    "BEL - Bharat Electronics Ltd": "BEL.NS",
    "HAL - Hindustan Aeronautics Ltd": "HAL.NS",
}

INDEX_ALIASES = {
    "NIFTY": "^NSEI",
    "NIFTY 50": "^NSEI",
    "NIFTY50": "^NSEI",
    "^NSEI": "^NSEI",
    "BANKNIFTY": "^NSEBANK",
    "BANK NIFTY": "^NSEBANK",
    "NIFTY BANK": "^NSEBANK",
    "^NSEBANK": "^NSEBANK",
    "FINNIFTY": "^CNXFIN",
    "FIN NIFTY": "^CNXFIN",
    "^CNXFIN": "^CNXFIN",
    "INDIA VIX": "^INDIAVIX",
    "INDIAVIX": "^INDIAVIX",
    "VIX": "^INDIAVIX",
    "^INDIAVIX": "^INDIAVIX",
    "NIFTY IT": "^CNXIT",
    "^CNXIT": "^CNXIT",
}


def parse_indian_option_query(raw_symbol: str):
    """Parse inputs like 'nifty 26000CE', 'BANKNIFTY 64500 PE', or 'RELIANCE 1350 CE'."""
    cleaned = " ".join(raw_symbol.strip().upper().split())
    match = re.match(r"^([A-Z0-9\s&.-]+?)\s*(\d+(?:\.\d+)?)\s*(CE|PE)$", cleaned)
    if not match:
        return None
    under_raw, strike_str, opt_type = match.groups()
    under_key = under_raw.strip()
    if under_key in INDEX_ALIASES:
        under_ticker = INDEX_ALIASES[under_key]
        under_label = under_key
    else:
        under_ticker = under_key if under_key.endswith(".NS") else f"{under_key}.NS"
        under_label = under_key.replace(".NS", "")
    return {
        "raw_query": cleaned,
        "underlying_label": under_label,
        "underlying_ticker": under_ticker,
        "strike": float(strike_str),
        "option_type": opt_type,
    }


def resolve_ticker(raw_symbol: str):
    cleaned = " ".join(raw_symbol.strip().upper().split())
    if not cleaned:
        return "^NSEI", None
    parsed_opt = parse_indian_option_query(cleaned)
    if parsed_opt:
        return parsed_opt["underlying_ticker"], parsed_opt
    if cleaned in INDEX_ALIASES:
        return INDEX_ALIASES[cleaned], None
    if (
        cleaned.startswith("^")
        or cleaned.endswith(".NS")
        or cleaned.endswith(".BO")
        or ("-" in cleaned and len(cleaned) > 12)
    ):
        return cleaned, None
    return f"{cleaned}.NS", None


def compute_strike_metrics(spot: float, strike: float, opt_type: str, step: float):
    diff_pts = strike - spot
    diff_pct = (diff_pts / spot) * 100.0 if spot else 0.0
    atm_strike = round(spot / step) * step if step > 0 else strike
    strikes_from_atm = (strike - atm_strike) / step if step > 0 else 0.0

    if abs(diff_pts) <= max(step * 0.25, spot * 0.001):
        zone = "ATM (At-The-Money)"
    elif opt_type == "CE":
        zone = "ITM (In-The-Money)" if spot > strike else "OTM (Out-Of-The-Money)"
    else:
        zone = "ITM (In-The-Money)" if spot < strike else "OTM (Out-Of-The-Money)"

    intrinsic = max(spot - strike, 0.0) if opt_type == "CE" else max(strike - spot, 0.0)
    return {
        "strike": strike,
        "opt_type": opt_type,
        "diff_pts": diff_pts,
        "diff_pct": diff_pct,
        "atm_strike": atm_strike,
        "strikes_from_atm": strikes_from_atm,
        "zone": zone,
        "intrinsic": intrinsic,
    }


# --- SIDEBAR CONTROLS ---
st.sidebar.header("🛠️ Terminal Controls")

search_filter = st.sidebar.text_input(
    "Filter Dropdown (Stock, Index, Name)",
    placeholder="e.g., nifty, bank, reliance, hal...",
).strip().lower()

matching_keys = [
    k for k in ALL_STOCKS.keys() if not search_filter or search_filter in k.lower()
]
if not matching_keys:
    matching_keys = list(ALL_STOCKS.keys())

selected_stock_name = st.sidebar.selectbox(
    "Search & Select Stock / Index", matching_keys, index=0
)
ticker_symbol = ALL_STOCKS[selected_stock_name]
parsed_option = None

# Unrestricted Custom Manual Ticker / Index / Option Input
custom_input = st.sidebar.text_input(
    "Or Type Any Stock, Index or Option Manually",
    placeholder="e.g., NIFTY 26000CE, BANKNIFTY, IOC.NS, AAPL250117C00250000",
)
if custom_input.strip():
    ticker_symbol, parsed_option = resolve_ticker(custom_input)

with st.sidebar.expander("🎯 Index Strike & ITM/OTM Helper", expanded=bool(parsed_option)):
    strike_step = float(
        st.selectbox(
            "Strike Step Interval",
            [50, 100, 200, 500],
            index=0 if ticker_symbol == "^NSEI" else (3 if ticker_symbol == "^NSEBANK" else 1),
        )
    )
    helper_opt_type = st.selectbox(
        "Option Side",
        ["CE", "PE"],
        index=0 if not parsed_option or parsed_option["option_type"] == "CE" else 1,
    )
    custom_strike_val = st.number_input(
        "Custom Strike Price",
        min_value=0.0,
        value=float(parsed_option["strike"]) if parsed_option else 26000.0,
        step=strike_step,
        format="%.2f",
    )

timeframe = st.sidebar.selectbox(
    "Select Timeframe / Interval", ["1m", "5m", "15m", "1h", "1d"], index=2
)
period_map = {
    "1m": "7d",
    "5m": "60d",
    "15m": "60d",
    "1h": "730d",
    "1d": "max",
}
period = period_map.get(timeframe, "60d")


# --- DATA ENGINE ---
@st.cache_data(ttl=30)
def load_data(symbol, period, interval):
    df = yf.download(symbol, period=period, interval=interval, progress=False)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    if df is None or df.empty:
        return pd.DataFrame()
    if "Volume" not in df.columns:
        df["Volume"] = 0.0
    df.dropna(subset=["Open", "High", "Low", "Close"], inplace=True)
    return df


data = load_data(ticker_symbol, period, timeframe)

if data.empty:
    st.error(
        f"No market data found for `{ticker_symbol}`. For Indian indices use `^NSEI` / `^NSEBANK`, "
        "for NSE stocks use `SYMBOL.NS`, or enter a valid Yahoo Finance ticker."
    )
    st.stop()


# --- TECHNICAL & ANALYTICS ENGINE ---
def compute_analytics(df):
    out = df.copy()
    out["EMA_9"] = out["Close"].ewm(span=9, adjust=False).mean()
    out["EMA_21"] = out["Close"].ewm(span=21, adjust=False).mean()
    out["EMA_50"] = out["Close"].ewm(span=50, adjust=False).mean()

    vol_series = out["Volume"].fillna(0.0)
    out["Vol_SMA20"] = vol_series.rolling(window=20, min_periods=1).mean()
    out["Volume_Surge"] = (vol_series > 0) & (vol_series > (1.5 * out["Vol_SMA20"]))

    delta = out["Close"].diff()
    gain = delta.where(delta > 0, 0).rolling(window=14, min_periods=1).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=14, min_periods=1).mean()
    rs = gain / loss.replace(0, np.nan)
    out["RSI"] = (100 - (100 / (1 + rs))).fillna(50.0)

    exp1 = out["Close"].ewm(span=12, adjust=False).mean()
    exp2 = out["Close"].ewm(span=26, adjust=False).mean()
    out["MACD"] = exp1 - exp2
    out["MACD_Signal"] = out["MACD"].ewm(span=9, adjust=False).mean()
    out["MACD_Hist"] = out["MACD"] - out["MACD_Signal"]

    out["Signal"] = 0
    out.loc[
        (out["EMA_9"] > out["EMA_21"])
        & (out["EMA_9"].shift(1) <= out["EMA_21"].shift(1))
        & (out["Volume_Surge"]),
        "Signal",
    ] = 1
    out.loc[
        (out["EMA_9"] < out["EMA_21"])
        & (out["EMA_9"].shift(1) >= out["EMA_21"].shift(1))
        & (out["Volume_Surge"]),
        "Signal",
    ] = -1

    out["Bull_FVG_Low"] = np.nan
    out["Bull_FVG_High"] = np.nan
    out["Bear_FVG_Low"] = np.nan
    out["Bear_FVG_High"] = np.nan

    for i in range(1, len(out) - 1):
        if out["Low"].iloc[i + 1] > out["High"].iloc[i - 1]:
            out.iloc[i, out.columns.get_loc("Bull_FVG_Low")] = out["High"].iloc[i - 1]
            out.iloc[i, out.columns.get_loc("Bull_FVG_High")] = out["Low"].iloc[i + 1]
        elif out["High"].iloc[i + 1] < out["Low"].iloc[i - 1]:
            out.iloc[i, out.columns.get_loc("Bear_FVG_Low")] = out["High"].iloc[i + 1]
            out.iloc[i, out.columns.get_loc("Bear_FVG_High")] = out["Low"].iloc[i - 1]

    return out


df = compute_analytics(data)

# --- CALCULATE METRICS & ACTION SETUP ---
latest_close = float(df["Close"].iloc[-1])
prev_close = float(df["Close"].iloc[-2]) if len(df) >= 2 else latest_close
price_change = latest_close - prev_close
pct_change = (price_change / prev_close) * 100 if prev_close else 0.0
day_high = float(df["High"].iloc[-1])
day_low = float(df["Low"].iloc[-1])

# Dynamic Support & Resistance based on recent 20 periods
support_level = round(float(df["Low"].tail(20).min()), 2)
resistance_level = round(float(df["High"].tail(20).max()), 2)

# Action Setup Evaluation
if pct_change >= 0 and df["EMA_9"].iloc[-1] > df["EMA_21"].iloc[-1]:
    action_signal = "🟢 BUY (Long)"
    stop_loss = round(day_low * 0.995, 2)
    target = round(latest_close + (latest_close - stop_loss) * 2.0, 2)
else:
    action_signal = "🔴 SELL (Short)"
    stop_loss = round(day_high * 1.005, 2)
    target = round(latest_close - (stop_loss - latest_close) * 2.0, 2)

# --- STRIKE & OPTION CONTEXT PANEL ---
active_strike = parsed_option["strike"] if parsed_option else custom_strike_val
active_opt_type = parsed_option["option_type"] if parsed_option else helper_opt_type
strike_info = compute_strike_metrics(latest_close, active_strike, active_opt_type, strike_step)

if parsed_option:
    st.info(
        f"**Option Query Detected (`{parsed_option['raw_query']}`):** `yfinance` does not stream NSE option-chain "
        f"candles directly, so the chart below tracks the underlying **`{ticker_symbol}`** at **`{latest_close:,.2f}`** "
        f"(Strike **`{active_strike:,.0f} {active_opt_type}`** is **`{strike_info['zone']}`**; "
        f"diff **`{strike_info['diff_pts']:+.2f}`** pts / **`{strike_info['diff_pct']:+.2f}%`**, "
        f"ATM ≈ **`{strike_info['atm_strike']:,.0f}`**, intrinsic ≈ **`₹{strike_info['intrinsic']:,.2f}`**). "
        "Verify live option premium & OI on [NSE India Option Chain](https://www.nseindia.in/option-chain) or "
        "[Sensibull Option Chain](https://web.sensibull.com/option-chain?tradingsymbol=NIFTY)."
    )

with st.expander("📐 Strike & OTM/ITM Distance Breakdown", expanded=bool(parsed_option)):
    sk1, sk2, sk3, sk4 = st.columns(4)
    sk1.metric("Selected Strike", f"{active_strike:,.0f} {active_opt_type}", strike_info["zone"])
    sk2.metric("Distance vs Spot", f"{strike_info['diff_pts']:+.2f} pts", f"{strike_info['diff_pct']:+.2f}%")
    sk3.metric("Nearest ATM Strike", f"{strike_info['atm_strike']:,.0f}", f"{strike_info['strikes_from_atm']:+.1f} steps")
    sk4.metric("Intrinsic Value (Est.)", f"₹{strike_info['intrinsic']:,.2f}", f"Spot ₹{latest_close:,.2f}")

# --- DASHBOARD METRICS BAR ---
col1, col2, col3, col4 = st.columns(4)
col1.metric(
    "Active Security", ticker_symbol, f"{pct_change:+.2f}%", delta_color="normal"
)
col2.metric("Latest Close", f"₹{latest_close:,.2f}")
col3.metric("Candle Bars Analyzed", f"{len(df):,}")
col4.metric(
    "Volume Surge Count", int(df["Volume_Surge"].fillna(False).sum())
)

# --- LIVE INSTITUTIONAL ACTION PANEL ---
st.markdown("### 📊 Live Institutional Action & Risk Setup Panel")
act_col1, act_col2, act_col3, act_col4, act_col5 = st.columns(5)
act_col1.metric("Action Setup", action_signal)
act_col2.metric("Suggested Stop-Loss", f"₹{stop_loss:,.2f}")
act_col3.metric("Suggested Target", f"₹{target:,.2f}")
act_col4.metric("Support Level", f"₹{support_level:,.2f}")
act_col5.metric("Resistance Level", f"₹{resistance_level:,.2f}")

st.markdown("---")

# --- INTERACTIVE TRADINGVIEW-STYLE PLOTLY CHART ---
fig = make_subplots(
    rows=4,
    cols=1,
    shared_xaxes=True,
    vertical_spacing=0.03,
    row_heights=[0.5, 0.18, 0.16, 0.16],
)

# 1. Price Action & EMAs (Row 1)
fig.add_trace(
    go.Candlestick(
        x=df.index,
        open=df["Open"],
        high=df["High"],
        low=df["Low"],
        close=df["Close"],
        name="OHLC Price",
    ),
    row=1,
    col=1,
)
if parsed_option:
    fig.add_hline(
        y=active_strike,
        line_dash="dot",
        line_color="#FFD700",
        annotation_text=f"Strike {active_strike:,.0f} {active_opt_type}",
        annotation_position="top left",
        row=1,
        col=1,
    )
fig.add_trace(
    go.Scatter(
        x=df.index,
        y=df["EMA_9"],
        line=dict(color="#2962FF", width=1.2),
        name="EMA 9",
    ),
    row=1,
    col=1,
)
fig.add_trace(
    go.Scatter(
        x=df.index,
        y=df["EMA_21"],
        line=dict(color="#FF6D00", width=1.2),
        name="EMA 21",
    ),
    row=1,
    col=1,
)
fig.add_trace(
    go.Scatter(
        x=df.index,
        y=df["EMA_50"],
        line=dict(color="#9C27B0", width=1.5),
        name="EMA 50",
    ),
    row=1,
    col=1,
)

# Fair Value Gap Zones Overlay (Recent 150 bars)
recent_df = df.tail(150)
for idx, row in recent_df.iterrows():
    if not np.isnan(row["Bull_FVG_Low"]):
        fig.add_shape(
            type="rect",
            x0=idx,
            x1=df.index[-1],
            y0=row["Bull_FVG_Low"],
            y1=row["Bull_FVG_High"],
            fillcolor="rgba(0, 230, 118, 0.15)",
            line=dict(width=0),
            row=1,
            col=1,
        )
    if not np.isnan(row["Bear_FVG_Low"]):
        fig.add_shape(
            type="rect",
            x0=idx,
            x1=df.index[-1],
            y0=row["Bear_FVG_Low"],
            y1=row["Bear_FVG_High"],
            fillcolor="rgba(255, 23, 68, 0.15)",
            line=dict(width=0),
            row=1,
            col=1,
        )

# Buy/Sell Signals Execution Markers
buy_signals = df[df["Signal"] == 1]
sell_signals = df[df["Signal"] == -1]

fig.add_trace(
    go.Scatter(
        x=buy_signals.index,
        y=buy_signals["Low"] * 0.995,
        mode="markers",
        marker=dict(symbol="triangle-up", size=14, color="#00E676"),
        name="Bullish Volume Crossover",
    ),
    row=1,
    col=1,
)
fig.add_trace(
    go.Scatter(
        x=sell_signals.index,
        y=sell_signals["High"] * 1.005,
        mode="markers",
        marker=dict(symbol="triangle-down", size=14, color="#FF1744"),
        name="Bearish Volume Crossover",
    ),
    row=1,
    col=1,
)

# 2. Volume Profile with Surge Highlighting (Row 2)
vol_colors = [
    "#FFD700"
    if row["Volume_Surge"]
    else ("#00E676" if row["Close"] >= row["Open"] else "#FF1744")
    for _, row in df.iterrows()
]
fig.add_trace(
    go.Bar(
        x=df.index,
        y=df["Volume"],
        marker_color=vol_colors,
        name="Volume (Gold=Surge)",
    ),
    row=2,
    col=1,
)

# 3. RSI Oscillator Subplot (Row 3)
fig.add_trace(
    go.Scatter(
        x=df.index,
        y=df["RSI"],
        line=dict(color="#26A69A", width=1.5),
        name="RSI (14)",
    ),
    row=3,
    col=1,
)
fig.add_hline(y=70, line_dash="dash", line_color="#FF5252", row=3, col=1)
fig.add_hline(y=30, line_dash="dash", line_color="#69F0AE", row=3, col=1)

# 4. MACD Subplot (Row 4)
fig.add_trace(
    go.Scatter(
        x=df.index,
        y=df["MACD"],
        line=dict(color="#2962FF", width=1.2),
        name="MACD Line",
    ),
    row=4,
    col=1,
)
fig.add_trace(
    go.Scatter(
        x=df.index,
        y=df["MACD_Signal"],
        line=dict(color="#FF6D00", width=1.2),
        name="Signal Line",
    ),
    row=4,
    col=1,
)
hist_colors = [
    "#00E676" if val >= 0 else "#FF1744" for val in df["MACD_Hist"]
]
fig.add_trace(
    go.Bar(
        x=df.index,
        y=df["MACD_Hist"],
        marker_color=hist_colors,
        name="MACD Histogram",
    ),
    row=4,
    col=1,
)

# Interactive TradingView-Like Global Layout Configuration (With Lowered Legend)
fig.update_layout(
    template="plotly_dark",
    height=950,
    xaxis_rangeslider_visible=False,
    dragmode="zoom",
    hovermode="x unified",
    margin=dict(l=10, r=10, t=50, b=10),
    legend=dict(
        orientation="h",
        yanchor="bottom",
        y=1.06,
        xanchor="left",
        x=0.0,
        bgcolor="rgba(0,0,0,0.4)",
    ),
)

# Configure Axis Tooltips & Spikelines
fig.update_xaxes(
    showspikes=True,
    spikemode="across",
    spikesnap="cursor",
    spikecolor="#888888",
    spikethickness=1,
)
fig.update_yaxes(
    side="right",
    showspikes=True,
    spikecolor="#888888",
    spikethickness=1,
)

# Display interactive chart
st.plotly_chart(
    fig,
    use_container_width=True,
    config={
        "scrollZoom": True,
        "displayModeBar": True,
        "modeBarButtonsToAdd": ["drawline", "drawrect", "eraseshape"],
    },
)

# --- RAW DATA & ANALYTICS INSPECTOR ---
if st.checkbox("🔍 Inspect Underlying DataFrame, SMC Zones & Signals"):
    st.dataframe(
        df[
            [
                "Open",
                "High",
                "Low",
                "Close",
                "Volume",
                "RSI",
                "MACD",
                "Volume_Surge",
                "Signal",
            ]
        ].tail(100),
        use_container_width=True,
    )

try:
    from utils.auto_end_recorder import end_of_page_auto_record, publish_page_picks

    _page_data = df.tail(20) if "df" in locals() and isinstance(df, pd.DataFrame) and not df.empty else None
    publish_page_picks("16_Advanced_SMC_Terminal", _page_data)
    end_of_page_auto_record("16_Advanced_SMC_Terminal")
except Exception:
    pass
