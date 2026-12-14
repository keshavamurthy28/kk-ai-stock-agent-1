from __future__ import annotations

import base64
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
from typing import Any
import urllib.error
import urllib.request

import numpy as np
import pandas as pd
import pytz
import streamlit as st

IST = pytz.timezone("Asia/Kolkata")
LEDGER_DIR = Path("data_ledger")
LEDGER_DIR.mkdir(parents=True, exist_ok=True)
LEDGER_FILE = LEDGER_DIR / "pick_click_ledger.csv"

MAIN_LEDGER_DIR = Path("data")
MAIN_LEDGER_DIR.mkdir(parents=True, exist_ok=True)
MAIN_LEDGER_JSON = MAIN_LEDGER_DIR / "profit_analyser_ledger.json"

LEDGER_COLUMNS = [
    "pick_id",
    "logged_at_ist",
    "session_date",
    "iso_week",
    "module",
    "symbol",
    "side",
    "entry_price",
    "stop_loss",
    "target_1",
    "target_2",
    "notes",
]

IGNORE_TOKENS = {"", "NONE", "NAN", "NULL", "WAIT", "SKIP", "NO_TRADE", "NEUTRAL"}


def _normalize_symbol(sym: str) -> str:
    s = str(sym or "").strip().upper()
    if not s or s in IGNORE_TOKENS or "WAIT" in s or "SKIP" in s:
        return ""
    if "_CE" in s or "_PE" in s or s.endswith("CE") or s.endswith("PE"):
        return s
    if s.endswith(".NS") or s.endswith(".BO") or s.startswith("^"):
        return s
    return f"{s}.NS"


def _make_pick_id(ts_str: str, module: str, symbol: str, side: str, entry: float) -> str:
    raw = f"{ts_str}|{module}|{symbol}|{side}|{entry:.4f}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def top_n_picks(picks: list[dict], n: int) -> list[dict]:
    """Enforces exact Top N selection (e.g., Top 2, Top 3, Top 5)."""
    return list(picks[: max(0, int(n))])


def _gh_secrets() -> tuple[str, str, str]:
    token = os.getenv("GITHUB_TOKEN", "").strip()
    repo = os.getenv("GITHUB_REPO", "keshavamurthy28/kk-ai-stock-agent-1").strip()
    branch = os.getenv("GITHUB_BRANCH", "main").strip()
    try:
        if not token and "GITHUB_TOKEN" in st.secrets:
            token = str(st.secrets["GITHUB_TOKEN"]).strip()
        if "GITHUB_REPO" in st.secrets:
            repo = str(st.secrets["GITHUB_REPO"]).strip()
        if "GITHUB_BRANCH" in st.secrets:
            branch = str(st.secrets["GITHUB_BRANCH"]).strip()
    except Exception:
        pass
    return token, repo, branch


def _push_json_to_github(file_path: str, payload_list: list[dict[str, Any]], commit_msg: str) -> None:
    token, repo, branch = _gh_secrets()
    if not token or not repo:
        return
    api_url = f"https://api.github.com/repos/{repo}/contents/{file_path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "kk-ai-stock-agent-1",
    }
    sha = None
    try:
        req_get = urllib.request.Request(f"{api_url}?ref={branch}", headers=headers, method="GET")
        with urllib.request.urlopen(req_get, timeout=8) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
            sha = meta.get("sha")
    except Exception:
        sha = None

    encoded = base64.b64encode(json.dumps(payload_list, indent=2, default=str).encode("utf-8")).decode("utf-8")
    body: dict[str, Any] = {
        "message": commit_msg,
        "content": encoded,
        "branch": branch,
    }
    if sha:
        body["sha"] = sha

    try:
        req_put = urllib.request.Request(
            api_url,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="PUT",
        )
        urllib.request.urlopen(req_put, timeout=10)
    except Exception:
        pass


def _sync_rows_to_profit_analyser(new_rows: list[dict[str, Any]]) -> None:
    """Forwards every recorded pick into data/profit_analyser_ledger.json and GitHub with timestamped ID."""
    if not new_rows:
        return

    existing_trades: list[dict[str, Any]] = []
    if MAIN_LEDGER_JSON.exists():
        try:
            raw = json.loads(MAIN_LEDGER_JSON.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                existing_trades = raw
        except Exception:
            existing_trades = []

    by_id = {str(t.get("trade_id")): t for t in existing_trades if t.get("trade_id")}
    added = 0

    for r in new_rows:
        sym = str(r.get("symbol", "")).strip().upper()
        entry = float(r.get("entry_price", 0.0) or 0.0)
        if not sym or entry <= 0:
            continue
        side = str(r.get("side", "BUY")).upper()
        is_short = "SELL" in side or "SHORT" in side
        sl = float(r.get("stop_loss", 0.0) or round(entry * (1.02 if is_short else 0.98), 2))
        t1 = float(r.get("target_1", 0.0) or round(entry * (0.97 if is_short else 1.03), 2))
        t2 = float(r.get("target_2", 0.0) or round(entry * (0.94 if is_short else 1.06), 2))
        pg = str(r.get("module", "Scanner_Module")).strip()
        ts_clean = str(r.get("logged_at_ist", "")).replace(" IST", "").strip()
        dt_parsed = pd.to_datetime(ts_clean, errors="coerce")
        if pd.notna(dt_parsed):
            dt_token = dt_parsed.strftime("%Y%m%d_%H%M")
        else:
            date_tag = str(r.get("session_date", "")).replace("-", "")
            dt_token = f"{date_tag}_0000"
        tid = f"PKL_{dt_token}_{pg}_{sym}"

        if tid not in by_id:
            by_id[tid] = {
                "trade_id": tid,
                "recorded_at_ist": ts_clean,
                "bucket_ist": ts_clean[:16],
                "source_page": pg,
                "symbol": sym,
                "side": "SELL" if is_short else "BUY",
                "qty": 65,
                "entry": entry,
                "sl": sl,
                "t1": t1,
                "t2": t2,
                "last_observed_px": entry,
                "max_seen_px": entry,
                "min_seen_px": entry,
                "t1_hit": False,
                "t2_hit": False,
                "sl_hit": False,
                "target_status": "PENDING_TARGET",
                "status": "AUTO_TRACKED",
                "exit_price": None,
                "notes": str(r.get("notes") or f"Auto-recorded from {pg}"),
            }
            added += 1

    if added > 0:
        merged_list = list(by_id.values())
        MAIN_LEDGER_JSON.write_text(json.dumps(merged_list, indent=2, default=str), encoding="utf-8")
        _push_json_to_github(
            "data/profit_analyser_ledger.json",
            merged_list,
            f"Auto-record {added} picks from pages",
        )


def load_ledger() -> pd.DataFrame:
    if LEDGER_FILE.exists():
        try:
            df = pd.read_csv(LEDGER_FILE)
            for col in LEDGER_COLUMNS:
                if col not in df.columns:
                    df[col] = np.nan
            df = df[LEDGER_COLUMNS].drop_duplicates(subset=["pick_id"], keep="first")
            return df.reset_index(drop=True)
        except Exception:
            pass
    return pd.DataFrame(columns=LEDGER_COLUMNS)


def save_ledger(df: pd.DataFrame) -> pd.DataFrame:
    clean = df.copy()
    for col in LEDGER_COLUMNS:
        if col not in clean.columns:
            clean[col] = np.nan
    clean = clean[LEDGER_COLUMNS].drop_duplicates(subset=["pick_id"], keep="first").reset_index(drop=True)
    clean.to_csv(LEDGER_FILE, index=False)
    return clean


def record_picks(module_name: str, picks: list[dict], dedupe_within_minute: bool = True) -> int:
    """Appends picks permanently to both CSV ledger and Profit Analyser GitHub JSON ledger."""
    if not picks:
        return 0

    now_ist = datetime.now(IST)
    ts_str = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")
    session_date = now_ist.strftime("%Y-%m-%d")
    iso_week = f"{now_ist.isocalendar().year}-W{now_ist.isocalendar().week:02d}"

    existing = load_ledger()
    existing_ids = set(existing["pick_id"].dropna().astype(str)) if not existing.empty else set()

    new_rows = []
    for p in picks:
        sym = _normalize_symbol(p.get("symbol", ""))
        if not sym:
            continue
        side = str(p.get("side", "BUY")).strip().upper()
        entry = float(p.get("entry", p.get("entry_price", 0.0)) or 0.0)
        if entry <= 0:
            continue
        sl = float(p.get("sl", p.get("stop_loss", 0.0)) or 0.0)
        t1 = float(p.get("t1", p.get("target_1", 0.0)) or 0.0)
        t2 = float(p.get("t2", p.get("target_2", 0.0)) or 0.0)
        notes = str(p.get("notes", "")).strip()

        bucket_ts = now_ist.strftime("%Y-%m-%d %H:%M") if dedupe_within_minute else ts_str
        pid = _make_pick_id(bucket_ts, module_name, sym, side, entry)
        if pid in existing_ids:
            continue
        existing_ids.add(pid)

        new_rows.append({
            "pick_id": pid,
            "logged_at_ist": ts_str,
            "session_date": session_date,
            "iso_week": iso_week,
            "module": module_name,
            "symbol": sym,
            "side": side,
            "entry_price": round(entry, 2),
            "stop_loss": round(sl, 2),
            "target_1": round(t1, 2),
            "target_2": round(t2, 2),
            "notes": notes,
        })

    if not new_rows:
        return 0

    combined = pd.concat([existing, pd.DataFrame(new_rows)], ignore_index=True)
    save_ledger(combined)
    _sync_rows_to_profit_analyser(new_rows)
    return len(new_rows)


def import_historical_csv(uploaded_file) -> tuple[int, int]:
    """Merges an uploaded historical CSV into the permanent ledger without losing existing rows."""
    incoming = pd.read_csv(uploaded_file)
    if incoming.empty:
        return 0, len(load_ledger())

    now_ist = datetime.now(IST)
    default_ts = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")
    default_date = now_ist.strftime("%Y-%m-%d")
    default_week = f"{now_ist.isocalendar().year}-W{now_ist.isocalendar().week:02d}"

    rows = []
    for _, r in incoming.iterrows():
        ts_val = str(r.get("logged_at_ist", default_ts))
        dt_parsed = pd.to_datetime(ts_val.replace(" IST", ""), errors="coerce")
        if pd.notna(dt_parsed):
            s_date = dt_parsed.strftime("%Y-%m-%d")
            i_week = f"{dt_parsed.isocalendar().year}-W{dt_parsed.isocalendar().week:02d}"
        else:
            s_date = str(r.get("session_date", default_date))
            i_week = str(r.get("iso_week", default_week))

        mod_val = str(r.get("module", "Imported Historical Pick"))
        sym_val = _normalize_symbol(r.get("symbol", ""))
        if not sym_val:
            continue
        side_val = str(r.get("side", "BUY")).strip().upper()
        entry_val = float(r.get("entry_price", r.get("entry", 0.0)) or 0.0)
        sl_val = float(r.get("stop_loss", r.get("sl", 0.0)) or 0.0)
        t1_val = float(r.get("target_1", r.get("t1", 0.0)) or 0.0)
        t2_val = float(r.get("target_2", r.get("t2", 0.0)) or 0.0)
        notes_val = str(r.get("notes", ""))

        pid = str(r.get("pick_id", "")).strip()
        if not pid or pid == "nan":
            pid = _make_pick_id(ts_val, mod_val, sym_val, side_val, entry_val)

        rows.append({
            "pick_id": pid,
            "logged_at_ist": ts_val,
            "session_date": s_date,
            "iso_week": i_week,
            "module": mod_val,
            "symbol": sym_val,
            "side": side_val,
            "entry_price": round(entry_val, 2),
            "stop_loss": round(sl_val, 2),
            "target_1": round(t1_val, 2),
            "target_2": round(t2_val, 2),
            "notes": notes_val,
        })

    existing = load_ledger()
    before_cnt = len(existing)
    merged = pd.concat([existing, pd.DataFrame(rows)], ignore_index=True)
    merged = save_ledger(merged)
    _sync_rows_to_profit_analyser(rows)
    added_cnt = max(0, len(merged) - before_cnt)
    return added_cnt, len(merged)
