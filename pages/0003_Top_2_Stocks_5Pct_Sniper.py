from __future__ import annotations

from datetime import datetime, time as dt_time
import math
import time
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import pytz
import streamlit as st
import yfinance as yf
from utils.auto_end_recorder import (
    _load_ledger_trades,
    _merge_trades_by_id,
    _save_ledger_trades,
    end_of_page_auto_record,
    publish_page_picks,
)
from utils.market_helpers import (
    batch_download_ohlcv,
    compute_adx,
    extract_ticker_df,
    five_min_bucket,
)

st.set_page_config(
    page_title="Top 2 Stocks (5% Profit Sniper) | Expert AI Analyser",
    layout="wide",
)

IST_ZONE = ZoneInfo("Asia/Kolkata")
ist = pytz.timezone("Asia/Kolkata")
now_ist = datetime.now(ist)
is_market_open = (
    now_ist.weekday() < 5
    and dt_time(9, 15) <= now_ist.time() <= dt_time(15, 30)
)

PAGE_KEY = "0003_Top_2_Stocks_5Pct_Sniper"

# High-liquidity NSE F&O / Nifty 100 universe for clean Kite execution
LIQUID_NSE_UNIVERSE = [
    "RELIANCE", "TCS", "HDFCBANK", "ICICIBANK", "INFY", "SBIN", "BHARTIARTL",
    "ITC", "LT", "AXISBANK", "KOTAKBANK", "BAJFINANCE", "MARUTI", "TATAMOTORS",
    "SUNPHARMA", "TITAN", "ADANIENT", "ADANIPORTS", "HCLTECH", "WIPRO",
    "NTPC", "POWERGRID", "ONGC", "COALINDIA", "TATASTEEL", "JSWSTEEL",
    "HINDALCO", "BEL", "HAL", "TRENT", "ZOMATO", "DLF", "INDIGO",
    "BAJAJ-AUTO", "M&M", "EICHERMOT", "HEROMOTOCO", "ASIANPAINT", "ULTRACEMCO",
    "GRASIM", "TECHM", "CIPLA", "DRREDDY", "DIVISLAB", "APOLLOHOSP",
    "BANKBARODA", "PNB", "CANBK", "PFC", "RECLTD", "IRCTC", "TATAPOWER",
    "SIEMENS", "ABB", "CGPOWER", "BHEL", "TVSMOTOR", "PERSISTENT", "COFORGE",
]


@st.cache_data(ttl=60)
def scan_top_2_stocks_for_5pct(target_pct: float = 5.0) -> dict[str, Any]:
    """Scan liquid NSE stocks using 5m intraday + 1d daily data and rank top 2 BUY setups."""
    yf_syms = [f"{s}.NS" for s in LIQUID_NSE_UNIVERSE]
    raw_5m = batch_download_ohlcv(yf_syms + ["^NSEI"], period="5d", interval="5m", threads=True)
    raw_1d = batch_download_ohlcv(yf_syms, period="3mo", interval="1d", threads=True)

    nifty_df = extract_ticker_df(raw_5m, "^NSEI")
    nifty_day_chg = 0.0
    if not nifty_df.empty and len(nifty_df) >= 2:
        today_d = nifty_df.index[-1].date()
        prev_n = nifty_df[nifty_df.index.date < today_d]
        n_base = float(prev_n["Close"].iloc[-1]) if not prev_n.empty else float(nifty_df["Close"].iloc[0])
        if n_base > 0:
            nifty_day_chg = ((float(nifty_df["Close"].iloc[-1]) - n_base) / n_base) * 100.0

    candidates: list[dict[str, Any]] = []
    for sym in LIQUID_NSE_UNIVERSE:
        yf_sym = f"{sym}.NS"
        df = extract_ticker_df(raw_5m, yf_sym)
        df_d = extract_ticker_df(raw_1d, yf_sym)
        if df.empty or len(df) < 35 or df_d.empty or len(df_d) < 20:
            continue

        try:
            close = df["Close"].astype(float)
            high = df["High"].astype(float)
            low = df["Low"].astype(float)
            open_ = df["Open"].astype(float)
            vol = df["Volume"].astype(float)

            ltp = float(close.iloc[-1])
            if ltp < 50.0:
                continue

            today_d = df.index[-1].date()
            prev_df = df[df.index.date < today_d]
            prev_close = float(prev_df["Close"].iloc[-1]) if not prev_df.empty else float(close.iloc[0])
            day_chg_pct = ((ltp - prev_close) / prev_close) * 100.0 if prev_close > 0 else 0.0
            rel_strength = day_chg_pct - nifty_day_chg

            # Intraday EMAs & VWAP
            df["EMA9"] = close.ewm(span=9, adjust=False).mean()
            df["EMA20"] = close.ewm(span=20, adjust=False).mean()
            df["EMA50"] = close.ewm(span=50, adjust=False).mean()
            ema9 = float(df["EMA9"].iloc[-1])
            ema20 = float(df["EMA20"].iloc[-1])
            ema50 = float(df["EMA50"].iloc[-1])

            tp = (high + low + close) / 3.0
            if vol.sum() > 0:
                df["VWAP"] = (
                    (tp * vol).groupby(df.index.date).cumsum()
                    / vol.groupby(df.index.date).cumsum().replace(0, np.nan)
                ).fillna(df["EMA20"])
            else:
                df["VWAP"] = df["EMA20"]
            vwap = float(df["VWAP"].iloc[-1])

            # RSI(14)
            delta = close.diff()
            gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
            loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
            df["RSI"] = 100 - (100 / (1 + (gain / loss.replace(0, np.nan))))
            rsi = float(df["RSI"].iloc[-1])
            rsi_prev = float(df["RSI"].iloc[-3])
            rsi_slope = rsi - rsi_prev

            # MACD(12, 26, 9)
            ema12 = close.ewm(span=12, adjust=False).mean()
            ema26 = close.ewm(span=26, adjust=False).mean()
            macd_hist = (ema12 - ema26) - (ema12 - ema26).ewm(span=9, adjust=False).mean()
            hist_now = float(macd_hist.iloc[-1])
            hist_prev = float(macd_hist.iloc[-2])

            # ADX(14) & ATR(14)
            adx_series = compute_adx(df, 14)
            adx = float(adx_series.iloc[-1])
            tr = pd.concat([
                high - low,
                (high - close.shift(1)).abs(),
                (low - close.shift(1)).abs(),
            ], axis=1).max(axis=1)
            atr_5m = float(tr.rolling(14, min_periods=1).mean().iloc[-1])
            recent_swing_low = float(low.tail(12).min())

            # Daily ATR%, 20-day swing high & Daily EMA alignment
            d_tr = pd.concat([
                df_d["High"] - df_d["Low"],
                (df_d["High"] - df_d["Close"].shift(1)).abs(),
                (df_d["Low"] - df_d["Close"].shift(1)).abs(),
            ], axis=1).max(axis=1)
            daily_atr_pct = (float(d_tr.rolling(14, min_periods=1).mean().iloc[-1]) / ltp) * 100.0
            swing_high_20d = float(df_d["High"].iloc[-21:-1].max()) if len(df_d) >= 21 else float(df_d["High"].max())
            daily_ema9 = float(df_d["Close"].ewm(span=9, adjust=False).mean().iloc[-1])
            daily_ema20 = float(df_d["Close"].ewm(span=20, adjust=False).mean().iloc[-1])

            # Volume surge (latest 3 bars vs 20-bar avg)
            avg_vol = float(vol.tail(20).mean())
            recent_vol = float(vol.tail(3).mean())
            vol_ratio = (recent_vol / avg_vol) if avg_vol > 0 else 1.0

            # Anti-Chase, Wick-Rejection & Overextension Shield (prevents false SL hits)
            last_open = float(open_.iloc[-1])
            last_high = float(high.iloc[-1])
            last_low = float(low.iloc[-1])
            last_range = max(last_high - last_low, 0.01)
            upper_wick_ratio = (last_high - max(ltp, last_open)) / last_range
            vwap_dist_pct = ((ltp - vwap) / max(vwap, 0.01)) * 100.0
            stretch_atr = abs(ltp - ema9) / max(atr_5m, 0.05)

            if last_range >= 2.2 * max(atr_5m, 0.05) or stretch_atr >= 1.65:
                continue
            if vwap_dist_pct < 0.08 or vwap_dist_pct > 1.45:
                continue
            if upper_wick_ratio > 0.40 or ltp < last_open:
                continue

            # Must be multi-timeframe bullishly aligned & trending
            if not (ltp > vwap and ltp > ema9 and ema9 >= ema20 and ltp > daily_ema9 and daily_ema9 >= daily_ema20):
                continue
            if adx < 18.0 or hist_now <= 0 or hist_now < hist_prev:
                continue
            if rsi < 52.0 or rsi > 70.0 or rsi_slope < 0.0:
                continue

            # Conviction Scoring (0 - 100)
            score = 0
            reasons: list[str] = []

            if ltp > vwap and ltp > ema9 > ema20 > ema50:
                score += 25
                reasons.append(f"Full Bullish Alignment (Price ₹{ltp:,.2f} > VWAP ₹{vwap:,.2f} & 9/20/50 EMA)")
            else:
                score += 15
                reasons.append(f"Above VWAP (₹{vwap:,.2f}) & Short-Term EMAs")

            if adx >= 22.0:
                score += 18
                reasons.append(f"Strong Trend Strength (ADX {adx:.1f})")
            elif adx >= 16.0:
                score += 10
                reasons.append(f"Trending Move Building (ADX {adx:.1f})")

            if 55.0 <= rsi <= 68.0 and rsi_slope > 0:
                score += 18
                reasons.append(f"Ideal Momentum Zone (RSI {rsi:.1f}, rising {rsi_slope:+.1f})")
            elif 50.0 <= rsi <= 74.0:
                score += 10
                reasons.append(f"Healthy RSI ({rsi:.1f})")

            if vol_ratio >= 1.5:
                score += 17
                reasons.append(f"Institutional Volume Surge ({vol_ratio:.1f}x avg volume)")
            elif vol_ratio >= 1.15:
                score += 9
                reasons.append(f"Above-Average Volume ({vol_ratio:.1f}x)")

            if rel_strength >= 0.8:
                score += 12
                reasons.append(f"Market Leader: Outperforming Nifty 50 by {rel_strength:+.2f}%")
            elif rel_strength > 0:
                score += 6
                reasons.append(f"Outperforming Nifty ({rel_strength:+.2f}%)")

            if ltp >= swing_high_20d * 0.995:
                score += 10
                reasons.append(f"20-Day Breakout Zone (above ₹{swing_high_20d:,.2f})")

            # Entry, T1 (+2.0% Breakeven Lock), T2 (+5% Goal), and Structural Support SL (-2.0% to -3.2% below VWAP/Swing Low)
            entry = round(ltp, 2)
            t1 = round(entry * (1.0 + min(2.0, target_pct / 2.0) / 100.0), 2)
            t2 = round(entry * (1.0 + target_pct / 100.0), 2)
            structural_sl = min(vwap * 0.993, recent_swing_low * 0.995, entry - 2.2 * atr_5m)
            sl = round(max(entry * 0.968, min(structural_sl, entry * 0.980)), 2)

            sl_pct = ((sl - entry) / entry) * 100.0
            rr_ratio = round(target_pct / max(abs(sl_pct), 0.5), 2)

            candidates.append({
                "Symbol": sym,
                "LTP": entry,
                "DayChgPct": round(day_chg_pct, 2),
                "RelStrength": round(rel_strength, 2),
                "Score": int(min(score, 100)),
                "ADX": round(adx, 1),
                "RSI": round(rsi, 1),
                "VolRatio": round(vol_ratio, 2),
                "DailyATR_Pct": round(daily_atr_pct, 2),
                "VWAP": round(vwap, 2),
                "Entry": entry,
                "T1": t1,
                "T2": t2,
                "SL": sl,
                "SL_Pct": round(sl_pct, 2),
                "BreakevenTrigger": t1,
                "RR": rr_ratio,
                "Reasons": reasons,
                "ChartDF": df.tail(75).copy(),
            })
        except Exception:
            continue

    candidates.sort(key=lambda x: (x["Score"], x["RelStrength"], x["VolRatio"]), reverse=True)
    return {
        "nifty_chg": round(nifty_day_chg, 2),
        "scanned_count": len(LIQUID_NSE_UNIVERSE),
        "qualified_count": len(candidates),
        "top2": candidates[:2],
        "runner_ups": candidates[2:6],
    }


def _render_stock_chart(pick: dict[str, Any], target_pct: float) -> go.Figure:
    df_c = pick["ChartDF"]
    fig = make_subplots(
        rows=3, cols=1, shared_xaxes=True, vertical_spacing=0.04,
        row_heights=[0.62, 0.18, 0.20],
    )
    fig.add_trace(
        go.Candlestick(
            x=df_c.index, open=df_c["Open"], high=df_c["High"], low=df_c["Low"], close=df_c["Close"],
            name=pick["Symbol"], increasing_line_color="#00E676", decreasing_line_color="#FF5252",
        ),
        row=1, col=1,
    )
    fig.add_trace(go.Scatter(x=df_c.index, y=df_c["EMA9"], mode="lines", name="9 EMA", line=dict(color="#00E5FF", width=1.4)), row=1, col=1)
    fig.add_trace(go.Scatter(x=df_c.index, y=df_c["EMA20"], mode="lines", name="20 EMA", line=dict(color="#FFD700", width=1.5)), row=1, col=1)
    fig.add_trace(go.Scatter(x=df_c.index, y=df_c["VWAP"], mode="lines", name="VWAP", line=dict(color="#FF9800", width=1.6, dash="longdash")), row=1, col=1)

    fig.add_hline(y=pick["T2"], line_dash="dash", line_color="#00E676", annotation_text=f"🎯 T2 (+{target_pct:.1f}%): ₹{pick['T2']:,.2f}", row=1, col=1)
    fig.add_hline(y=pick["T1"], line_dash="dot", line_color="#4DD0E1", annotation_text=f"T1 (+{target_pct/2:.1f}%): ₹{pick['T1']:,.2f}", row=1, col=1)
    fig.add_hline(y=pick["SL"], line_dash="dash", line_color="#FF5252", annotation_text=f"🛡️ SL ({pick['SL_Pct']:.1f}%): ₹{pick['SL']:,.2f}", row=1, col=1)

    vol_colors = ["#00E676" if c >= o else "#FF5252" for c, o in zip(df_c["Close"], df_c["Open"])]
    fig.add_trace(go.Bar(x=df_c.index, y=df_c["Volume"], name="Volume", marker_color=vol_colors, opacity=0.75), row=2, col=1)

    fig.add_trace(go.Scatter(x=df_c.index, y=df_c["RSI"], mode="lines", name="RSI (14)", line=dict(color="#BB86FC", width=1.5)), row=3, col=1)
    fig.add_hline(y=70, line_dash="dash", line_color="rgba(255,82,82,0.4)", row=3, col=1)
    fig.add_hline(y=50, line_dash="dash", line_color="rgba(0,230,118,0.4)", row=3, col=1)

    fig.update_layout(
        template="plotly_dark", height=540, margin=dict(l=10, r=75, t=25, b=20),
        xaxis_rangeslider_visible=False,
        legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="left", x=0),
        yaxis=dict(side="right", title="Price (₹)"),
        yaxis2=dict(side="right", title="Vol"),
        yaxis3=dict(side="right", title="RSI", range=[20, 85]),
    )
    return fig


# ------------------------------------------------------------------
# Header & Controls
# ------------------------------------------------------------------
h1, h2 = st.columns([3, 1.3])
with h1:
    st.title("🎯 Top 2 Stocks — 5% Profit Sniper (Kite Ready)")
    st.markdown(
        "Your **no-confusion, AI-filtered 2-stock daily BUY list** engineered for a clean **+5% target**, "
        "tight **capital-shield stop-loss**, and **exact Kite quantity & reason breakdown**."
    )
with h2:
    st.markdown("<br>", unsafe_allow_html=True)
    rc1, rc2 = st.columns([1.2, 1])
    with rc1:
        if st.button("🔄 Scan Now", type="primary", use_container_width=True):
            st.cache_data.clear()
            st.toast("Scanning liquid NSE stocks for top 2 setups...", icon="🎯")
            st.rerun()
    with rc2:
        auto_refresh = st.toggle("Auto (30s)", value=False)
    badge = "🟢 Market Open" if is_market_open else "🟡 Market Closed"
    st.caption(f"{badge} • **{now_ist.strftime('%I:%M:%S %p IST')}**")

st.markdown("---")

c1, c2, c3, c4 = st.columns([1.2, 1.0, 1.2, 0.9])
with c1:
    capital_per_stock = st.number_input("💰 Capital Per Stock (₹)", min_value=5000, max_value=5000000, value=50000, step=5000)
with c2:
    target_pct_in = st.number_input("🎯 Profit Goal (%)", min_value=2.0, max_value=10.0, value=5.0, step=0.5)
with c3:
    min_score_in = st.slider("🛡️ Minimum AI Conviction Score", min_value=45, max_value=85, value=60, step=5)
with c4:
    st.markdown("<br>", unsafe_allow_html=True)
    force_record_outside = st.checkbox("Test ledger log outside hours", value=False)

with st.spinner("Analyzing 5m intraday + 1d daily structure across liquid NSE leaders..."):
    scan_res = scan_top_2_stocks_for_5pct(target_pct=target_pct_in)

top2 = [p for p in scan_res["top2"] if p["Score"] >= min_score_in]

m1, m2, m3, m4 = st.columns(4)
m1.metric("Nifty 50 Benchmark", f"{scan_res['nifty_chg']:+.2f}%", "Intraday reference")
m2.metric("Stocks Scanned", f"{scan_res['scanned_count']}", "Liquid NSE F&O Leaders")
m3.metric("High-Conviction Qualified", f"{scan_res['qualified_count']}", f"Score ≥ {min_score_in}")
m4.metric("Today's Actionable Picks", f"{len(top2)} / 2", "Zero-noise Kite list")

st.markdown("---")

if not top2:
    st.warning(
        f"### 🛑 NO HIGH-CONVICTION STOCKS RIGHT NOW (Score ≥ {min_score_in})\n"
        "Market is choppy, below VWAP, or overextended. **Cash is a position** — wait for clean institutional volume + VWAP alignment before deploying capital in Kite."
    )
    picks_df = pd.DataFrame()
else:
    summary_rows = []
    for idx, pick in enumerate(top2, start=1):
        qty = max(1, math.floor(capital_per_stock / pick["Entry"]))
        invested = round(qty * pick["Entry"], 2)
        est_profit_t2 = round((pick["T2"] - pick["Entry"]) * qty, 2)
        est_risk = round((pick["Entry"] - pick["SL"]) * qty, 2)
        summary_rows.append({
            "Rank": f"#{idx}",
            "Kite Symbol (NSE)": pick["Symbol"],
            "AI Score": f"{pick['Score']}/100",
            "BUY Entry (₹)": f"₹{pick['Entry']:,.2f}",
            "Qty (for Capital)": qty,
            f"T1 (+{target_pct_in/2:.1f}%)": f"₹{pick['T1']:,.2f}",
            f"T2 Goal (+{target_pct_in:.1f}%)": f"₹{pick['T2']:,.2f} (+₹{est_profit_t2:,.0f})",
            "Hard SL (₹)": f"₹{pick['SL']:,.2f} ({pick['SL_Pct']:.1f}% | -₹{est_risk:,.0f})",
            "Move SL to Cost At": f"₹{pick['BreakevenTrigger']:,.2f}",
            "R:R": f"1 : {pick['RR']:.1f}",
        })

    picks_df = pd.DataFrame(summary_rows)
    st.subheader("🚀 Execute These Top 2 Stocks in Kite")
    st.dataframe(picks_df, use_container_width=True, hide_index=True)

    # Publish to Profit Analyser session store & permanent ledger
    ledger_picks = [
        {
            "symbol": p["Symbol"],
            "side": "BUY",
            "entry": float(p["Entry"]),
            "sl": float(p["SL"]),
            "t1": float(p["T1"]),
            "t2": float(p["T2"]),
            "qty": max(1, math.floor(capital_per_stock / p["Entry"])),
            "notes": f"Score {p['Score']}/100 | {' | '.join(p['Reasons'][:2])}",
        }
        for p in top2
    ]
    picks_store = st.session_state.setdefault("live_scanner_picks", {})
    picks_store["Top 2 Stocks 5% Sniper"] = ledger_picks

    if is_market_open or force_record_outside:
        now_z = datetime.now(IST_ZONE)
        bucket_str = five_min_bucket(now_z)
        ts_str = now_z.strftime("%Y-%m-%d %H:%M:%S")
        date_tag = now_z.strftime("%Y%m%d")
        new_ledger_rows = [
            {
                "trade_id": f"STK_{date_tag}_{bucket_str.replace(' ', '_').replace(':', '')}_{PAGE_KEY}_{lp['symbol']}",
                "recorded_at_ist": ts_str,
                "bucket_ist": bucket_str,
                "source_page": PAGE_KEY,
                "symbol": lp["symbol"],
                "side": "BUY",
                "qty": int(lp["qty"]),
                "entry": float(lp["entry"]),
                "sl": float(lp["sl"]),
                "t1": float(lp["t1"]),
                "t2": float(lp["t2"]),
                "status": "OPEN",
                "notes": lp["notes"],
            }
            for lp in ledger_picks
        ]
        existing_ledger = _load_ledger_trades(pull_remote=False)
        merged_ledger = _merge_trades_by_id(existing_ledger, new_ledger_rows)
        if len(merged_ledger) != len(existing_ledger):
            _save_ledger_trades(merged_ledger, commit_msg=f"Auto-track {PAGE_KEY} @ {bucket_str} IST")
        st.caption(f"📡 Auto-Recorded to Ledger & Tracker ({bucket_str} IST): {', '.join(lp['symbol'] for lp in ledger_picks)}")
    else:
        st.caption("📡 Ledger auto-recording is active during NSE market hours (09:15–15:30 IST).")

    for idx, pick in enumerate(top2, start=1):
        qty = max(1, math.floor(capital_per_stock / pick["Entry"]))
        est_profit_t2 = round((pick["T2"] - pick["Entry"]) * qty, 2)
        est_risk = round((pick["Entry"] - pick["SL"]) * qty, 2)

        st.markdown("---")
        st.markdown(f"## #{idx} • **{pick['Symbol']}** — AI Score **{pick['Score']}/100** (`{pick['DayChgPct']:+.2f}%` today)")

        k1, k2, k3, k4, k5 = st.columns(5)
        k1.metric("BUY Price", f"₹{pick['Entry']:,.2f}", f"Qty: {qty} shares")
        k2.metric(f"T1 (+{target_pct_in/2:.1f}%)", f"₹{pick['T1']:,.2f}", "Book 50% & Move SL to Cost")
        k3.metric(f"T2 Goal (+{target_pct_in:.1f}%)", f"₹{pick['T2']:,.2f}", f"+₹{est_profit_t2:,.0f} profit")
        k4.metric("Stop-Loss", f"₹{pick['SL']:,.2f}", f"{pick['SL_Pct']:.1f}% (-₹{est_risk:,.0f} max)")
        k5.metric("Vol / ADX / RSI", f"{pick['VolRatio']:.1f}x · {pick['ADX']:.0f}", f"RSI {pick['RSI']:.1f}")

        col_why, col_plan = st.columns([1.2, 1])
        with col_why:
            st.markdown("#### 🧠 Why Buy This Stock Today?")
            for r in pick["Reasons"]:
                st.markdown(f"- ✅ **{r}**")
            st.markdown(f"- 📊 **Daily Volatility (ATR%):** `{pick['DailyATR_Pct']:.2f}%` average daily swing.")
        with col_plan:
            st.markdown("#### 🛡️ Zero-Loss Kite Execution Plan")
            st.info(
                f"1. **Buy `{qty}` shares** of **`{pick['Symbol']}`** near **₹{pick['Entry']:,.2f}**.\n"
                f"2. **Place GTT / SL** immediately at **₹{pick['SL']:,.2f}** (max risk **₹{est_risk:,.0f}**).\n"
                f"3. **At T1 (₹{pick['T1']:,.2f}):** Book 50% & trail SL to **₹{pick['Entry']:,.2f}** (Zero-Loss).\n"
                f"4. **At T2 (₹{pick['T2']:,.2f}):** Exit remaining 50% for your **+{target_pct_in:.1f}%** goal."
            )

        st.plotly_chart(_render_stock_chart(pick, target_pct_in), use_container_width=True, config={"scrollZoom": True})

    if scan_res["runner_ups"]:
        with st.expander("👀 Runner-Up Watchlist (Rank #3–#6 — Backup Only)"):
            ru_df = pd.DataFrame([
                {
                    "Symbol": r["Symbol"], "Score": r["Score"], "LTP": r["LTP"],
                    "Day %": f"{r['DayChgPct']:+.2f}%", "RSI": r["RSI"], "ADX": r["ADX"],
                    "Vol Ratio": f"{r['VolRatio']:.2f}x", "T2 (+5%)": r["T2"], "SL": r["SL"],
                }
                for r in scan_res["runner_ups"]
            ])
            st.dataframe(ru_df, use_container_width=True, hide_index=True)

_ledger_list = st.session_state.get("live_scanner_picks", {}).get("Top 2 Stocks 5% Sniper", [])
publish_page_picks(PAGE_KEY, _ledger_list if _ledger_list else None, force=force_record_outside)

if auto_refresh:
    time.sleep(30)
    st.rerun()
