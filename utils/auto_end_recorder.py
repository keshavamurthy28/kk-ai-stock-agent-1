from __future__ import annotations

from datetime import datetime, time as dt_time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

IST_ZONE = ZoneInfo("Asia/Kolkata")
TRACKER_CSV_PATH = Path("data/market_tracker_log.csv")
AUTO_RECORD_SECONDS = 300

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


def _five_min_bucket_ist(dt_ist: datetime) -> str:
    floored = (dt_ist.minute // 5) * 5
    return dt_ist.replace(minute=floored, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M")


def _is_market_hours_ist(dt_ist: datetime) -> bool:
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


def _collect_session_rows_for_page(page_name: str) -> list[dict[str, Any]]:
    """Pulls matching picks from live_scanner_picks if present; otherwise records a page snapshot."""
    rows: list[dict[str, Any]] = []
    picks_map = st.session_state.get("live_scanner_picks", {})

    if isinstance(picks_map, dict):
        page_lower = page_name.lower()
        for scanner_key, items in picks_map.items():
            if not isinstance(items, list):
                continue
            key_lower = str(scanner_key).lower()
            if page_lower in key_lower or key_lower in page_lower:
                for item in items[:5]:
                    if not isinstance(item, dict):
                        continue
                    sym = str(item.get("symbol", "")).strip()
                    if not sym:
                        continue
                    entry_val = float(item.get("entry", item.get("ltp", 0.0)) or 0.0)
                    rows.append({
                        "symbol": sym,
                        "ltp": float(item.get("ltp", entry_val) or entry_val),
                        "change_pct": float(item.get("change_pct", 0.0) or 0.0),
                        "verdict": f"{item.get('side', 'BUY')} | {item.get('notes', '')}".strip(" |"),
                        "entry": entry_val,
                        "sl": float(item.get("sl", 0.0) or 0.0),
                        "t1": float(item.get("t1", 0.0) or 0.0),
                        "t2": float(item.get("t2", 0.0) or 0.0),
                        "trigger_status": f"END_HOOK:{scanner_key}",
                    })

    if not rows:
        rows.append({
            "symbol": page_name.replace(" ", "_").upper(),
            "ltp": 0.0,
            "change_pct": 0.0,
            "verdict": "PAGE_VIEWED",
            "entry": 0.0,
            "sl": 0.0,
            "t1": 0.0,
            "t2": 0.0,
            "trigger_status": "END_HOOK_SNAPSHOT",
        })
    return rows


def record_at_page_end(
    page_name: str,
    category: str = "Streamlit Page",
    force_outside_hours: bool = False,
) -> tuple[int, str]:
    now_z = datetime.now(IST_ZONE)
    if not force_outside_hours and not _is_market_hours_ist(now_z):
        return 0, f"Market closed (09:15–15:30 IST) • {now_z:%H:%M:%S} IST"

    bucket = _five_min_bucket_ist(now_z)
    df = _load_tracker_df()
    existing = set(
        zip(
            df["bucket_ist"].astype(str),
            df["page"].astype(str),
            df["symbol"].astype(str),
        )
    )

    candidate_rows = _collect_session_rows_for_page(page_name)
    appended: list[dict[str, Any]] = []

    for r in candidate_rows:
        sym = str(r.get("symbol", page_name)).strip()
        dedup_key = (bucket, page_name, sym)
        if dedup_key in existing:
            continue
        existing.add(dedup_key)
        appended.append({
            "recorded_at_ist": now_z.strftime("%Y-%m-%d %H:%M:%S"),
            "bucket_ist": bucket,
            "page": page_name,
            "category": category,
            "symbol": sym,
            "ltp": float(r.get("ltp", 0.0) or 0.0),
            "change_pct": float(r.get("change_pct", 0.0) or 0.0),
            "pcr": r.get("pcr"),
            "max_pain": r.get("max_pain"),
            "verdict": str(r.get("verdict", "ACTIVE")),
            "strike": r.get("strike"),
            "opt_type": r.get("opt_type"),
            "entry": float(r.get("entry", 0.0) or 0.0),
            "sl": float(r.get("sl", 0.0) or 0.0),
            "t1": float(r.get("t1", 0.0) or 0.0),
            "t2": float(r.get("t2", 0.0) or 0.0),
            "trigger_status": str(r.get("trigger_status", "END_HOOK_SNAPSHOT")),
        })

    if not appended:
        return 0, f"Already recorded `{page_name}` for `{bucket} IST`"

    updated = pd.concat([df, pd.DataFrame(appended, columns=TRACKER_COLUMNS)], ignore_index=True)
    TRACKER_CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    updated.to_csv(TRACKER_CSV_PATH, index=False)
    st.session_state["market_tracker_df"] = updated
    return len(appended), f"Recorded {len(appended)} row(s) for `{page_name}` @ `{bucket} IST`"


def end_of_page_auto_record(page_name: str, category: str = "Streamlit Page") -> None:
    """Call at the very bottom of any page to auto-record every 5m during IST market hours."""
    def _run_tick() -> None:
        added, msg = record_at_page_end(page_name=page_name, category=category)
        if added > 0:
            st.toast(msg, icon="📡")

    if hasattr(st, "fragment"):
        @st.fragment(run_every=AUTO_RECORD_SECONDS)
        def _frag() -> None:
            _run_tick()

        _frag()
    else:
        _run_tick()
