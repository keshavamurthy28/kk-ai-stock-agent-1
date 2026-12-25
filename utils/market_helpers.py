"""Shared market data, technical indicator, and formatting helpers.

Kept free of Streamlit dependencies so both Streamlit pages and background
CLI / GitHub Actions scripts can import these helpers safely.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Iterable

import numpy as np
import pandas as pd
import requests
import yfinance as yf


NSE_TRADING_HOLIDAYS_2026: set[date] = {
    date(2026, 1, 15),
    date(2026, 1, 26),
    date(2026, 3, 3),
    date(2026, 3, 26),
    date(2026, 3, 31),
    date(2026, 4, 3),
    date(2026, 4, 14),
    date(2026, 5, 1),
    date(2026, 5, 28),
    date(2026, 6, 26),
    date(2026, 9, 14),
    date(2026, 10, 2),
    date(2026, 10, 20),
    date(2026, 11, 10),
    date(2026, 11, 24),
    date(2026, 12, 25),
}


def is_nse_trading_day(d: date) -> bool:
    """Return True if the date is a weekday and not an NSE holiday."""
    return d.weekday() < 5 and d not in NSE_TRADING_HOLIDAYS_2026


NSE_OPTION_CHAIN_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.nseindia.com/option-chain",
}


def batch_download_ohlcv(
    symbols: Iterable[str],
    period: str = "30d",
    interval: str = "1d",
    threads: bool = True,
    start: date | datetime | str | None = None,
    end: date | datetime | str | None = None,
) -> pd.DataFrame:
    """Download OHLCV data for multiple Yahoo Finance symbols in one call."""
    unique_syms = list(dict.fromkeys(s for s in symbols if s))
    if not unique_syms:
        return pd.DataFrame()
    kwargs: dict = {
        "interval": interval,
        "group_by": "ticker",
        "progress": False,
        "threads": threads,
    }
    if start is not None or end is not None:
        if start is not None:
            kwargs["start"] = start
        if end is not None:
            kwargs["end"] = end
    else:
        kwargs["period"] = period
    raw = yf.download(unique_syms, **kwargs)
    return raw if raw is not None else pd.DataFrame()


def extract_ticker_df(raw: pd.DataFrame, yf_symbol: str) -> pd.DataFrame:
    """Extract a single ticker's clean OHLCV DataFrame from batch_download_ohlcv output."""
    if raw is None or raw.empty:
        return pd.DataFrame()
    if isinstance(raw.columns, pd.MultiIndex):
        if yf_symbol not in raw.columns.get_level_values(0):
            return pd.DataFrame()
        return raw[yf_symbol].dropna(how="all").copy()
    return raw.dropna(how="all").copy()


def compute_adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Compute Average Directional Index (ADX) series for an OHLC DataFrame."""
    high, low, close = df["High"], df["Low"], df["Close"]
    plus_dm = high.diff().clip(lower=0)
    minus_dm = (-low.diff()).clip(lower=0)
    plus_dm = plus_dm.where(plus_dm > minus_dm, 0.0)
    minus_dm = minus_dm.where(minus_dm > plus_dm, 0.0)
    tr = pd.concat(
        [
            (high - low),
            (high - close.shift(1)).abs(),
            (low - close.shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr = tr.ewm(alpha=1 / period, adjust=False).mean().replace(0, np.nan)
    plus_di = 100 * (plus_dm.ewm(alpha=1 / period, adjust=False).mean() / atr)
    minus_di = 100 * (minus_dm.ewm(alpha=1 / period, adjust=False).mean() / atr)
    dx = (
        100
        * (plus_di - minus_di).abs()
        / (plus_di + minus_di).replace(0, np.nan)
    ).fillna(0)
    return dx.ewm(alpha=1 / period, adjust=False).mean()


def five_min_bucket(dt_ist: datetime) -> str:
    """Floor an IST datetime to its 5-minute bucket string."""
    floored_min = (dt_ist.minute // 5) * 5
    return dt_ist.replace(minute=floored_min, second=0, microsecond=0).strftime(
        "%Y-%m-%d %H:%M"
    )


def format_expiry_label(
    exp_date: date, today_date: date, is_monthly: bool = False
) -> str:
    """Format an option expiry date with relative duration label."""
    delta_days = (exp_date - today_date).days
    date_str = exp_date.strftime("%d %b").lstrip("0")
    if delta_days == 0:
        rel = "Today"
    elif delta_days == 1:
        rel = "1 day"
    elif delta_days < 14:
        rel = f"{delta_days} days"
    elif delta_days < 60:
        rel = f"{max(2, round(delta_days / 7))} weeks"
    else:
        rel = f"{max(1, round(delta_days / 30))} months"
    return f"{date_str} ({rel}{' Monthly' if is_monthly else ''})"


def fetch_nse_json_direct(
    url: str = "https://www.nseindia.com/api/option-chain-indices?symbol=NIFTY",
) -> dict | None:
    """Fetch NSE option chain JSON with cookie warmup session."""
    try:
        sess = requests.Session()
        sess.get(
            "https://www.nseindia.com/option-chain",
            headers=NSE_OPTION_CHAIN_HEADERS,
            timeout=8,
        )
        resp = sess.get(url, headers=NSE_OPTION_CHAIN_HEADERS, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and data.get("records", {}).get("data"):
                return data
    except Exception:
        pass
    return None
