from __future__ import annotations

import base64
from datetime import datetime, time as dt_time
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import streamlit as st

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

SESSION_PICK_KEYS = (
    "live_scanner_picks",
    "scanner_picks",
    "active_picks",
    "trade_signals",
    "top_picks",
    "alpha_picks",
    "momentum_picks",
    "breakout_picks",
    "spurt_picks",
    "smc_setups",
)


def _now_ist() -> datetime:
    return datetime.now(IST_ZONE)


def _is_market_open_ist(dt_ist: datetime) -> bool:
    return dt_ist.weekday() < 5 and dt_time(9, 15) <= dt_ist.time() <= dt_time(15, 30)


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        if isinstance(val, str):
            cleaned = val.replace("₹", "").replace(",", "").replace("%", "").strip()
            if not cleaned:
                return default
            out = float(cleaned)
        else:
            out = float(val)
        return default if pd.isna(out) else out
    except Exception:
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(round(_safe_float(val, float(default))))
    except Exception:
        return default


def _gh_config() -> tuple[str | None, str, str, str]:
    try:
        token = st.secrets.get("GITHUB_TOKEN")
        repo = st.secrets.get("GITHUB_REPO", "keshavamurthy28/kk-ai-stock-agent-1")
        branch = st.secrets.get("GITHUB_BRANCH", "main")
        gh_path = st.secrets.get("GITHUB_LEDGER_PATH", "data/profit_analyser_ledger.json")
        return (str(token) if token else None, str(repo), str(branch), str(gh_path))
    except Exception:
        return (None, "keshavamurthy28/kk-ai-stock-agent-1", "main", "data/profit_analyser_ledger.json")


def _sync_ledger_to_github(trades: list[dict[str, Any]], commit_msg: str) -> bool:
    token, repo, branch, gh_path = _gh_config()
    if not token:
        return False
    url = f"https://api.github.com/repos/{repo}/contents/{gh_path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    sha = None
    try:
        get_res = requests.get(url, headers=headers, params={"ref": branch}, timeout=8)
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
        put_res = requests.put(url, headers=headers, json=payload, timeout=12)
        return put_res.status_code in (200, 201)
    except Exception:
        return False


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


def _save_tracker_df(df: pd.DataFrame) -> None:
    clean_df = df[TRACKER_COLUMNS].copy()
    st.session_state["market_tracker_df"] = clean_df
    try:
        TRACKER_CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
        clean_df.to_csv(TRACKER_CSV_PATH, index=False)
    except Exception:
        pass


def _load_ledger_trades() -> list[dict[str, Any]]:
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


def _save_ledger_trades(trades: list[dict[str, Any]], commit_msg: str) -> None:
    st.session_state["profit_analyser_trades"] = trades
    try:
        LEDGER_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
        LEDGER_JSON_PATH.write_text(json.dumps(trades, indent=2), encoding="utf-8")
    except Exception:
        pass
    if st.session_state.get("auto_sync_github_ledger", False):
        _sync_ledger_to_github(trades, commit_msg)


def _normalize_candidate(item: dict[str, Any], default_page: str) -> dict[str, Any] | None:
    sym = str(
        item.get("symbol")
        or item.get("ticker")
        or item.get("scrip")
        or item.get("contract")
        or item.get("name")
        or ""
    ).strip()
    if not sym:
        return None

    ltp = _safe_float(item.get("ltp") or item.get("price") or item.get("last_price"))
    entry = _safe_float(item.get("entry") or item.get("buy_price") or item.get("trigger"))
    if entry <= 0 and ltp > 0:
        entry = ltp

    sl = _safe_float(item.get("sl") or item.get("stop_loss") or item.get("stoploss"))
    t1 = _safe_float(item.get("t1") or item.get("target1") or item.get("target_1") or item.get("target"))
    t2 = _safe_float(item.get("t2") or item.get("target2") or item.get("target_2"))

    side = str(item.get("side") or item.get("direction") or item.get("action") or "BUY").upper()
    opt_type = str(item.get("opt_type") or item.get("option_type") or item.get("type") or "").upper()
    if opt_type not in ("CE", "PE"):
        if sym.endswith("CE") or " CE" in sym:
            opt_type = "CE"
        elif sym.endswith("PE") or " PE" in sym:
            opt_type = "PE"
        else:
            opt_type = ""

    is_bearish = ("SELL" in side) or ("SHORT" in side) or ("BEAR" in side) or (opt_type == "PE" and "BUY" not in side)

    if entry > 0:
        if sl <= 0:
            sl = round(entry * (1.20 if is_bearish else 0.80), 2)
        if t1 <= 0:
            t1 = round(entry * (0.75 if is_bearish else 1.25), 2)
        if t2 <= 0:
            t2 = round(entry * (0.55 if is_bearish else 1.50), 2)

    qty = max(_safe_int(item.get("qty") or item.get("quantity"), LOT_SIZE), 1)
    verdict = str(item.get("verdict") or item.get("signal") or item.get("status") or "ACTIVE").strip()
    category = str(item.get("category") or item.get("segment") or ("OPTIONS" if opt_type else "EQUITY")).strip()

    return {
        "page": str(item.get("page") or item.get("scanner") or default_page),
        "category": category,
        "symbol": sym,
        "side": "SELL" if is_bearish and opt_type == "" else "BUY",
        "opt_type": opt_type,
        "strike": str(item.get("strike") or ""),
        "qty": qty,
        "ltp": round(ltp, 2),
        "change_pct": round(_safe_float(item.get("change_pct") or item.get("pct_change") or item.get("change")), 2),
        "pcr": item.get("pcr"),
        "max_pain": item.get("max_pain"),
        "entry": round(entry, 2),
        "sl": round(sl, 2),
        "t1": round(t1, 2),
        "t2": round(t2, 2),
        "verdict": verdict,
        "notes": str(item.get("notes") or item.get("reason") or f"Projected setup from {default_page}"),
    }


def _collect_page_candidates(page_name: str) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    lsp = st.session_state.get("live_scanner_picks")
    if isinstance(lsp, dict):
        for src_page, items in lsp.items():
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, dict):
                        norm = _normalize_candidate(it, str(src_page or page_name))
                        if norm:
                            candidates.append(norm)
    elif isinstance(lsp, list):
        for it in lsp:
            if isinstance(it, dict):
                norm = _normalize_candidate(it, page_name)
                if norm:
                    candidates.append(norm)

    for key in SESSION_PICK_KEYS:
        if key == "live_scanner_picks":
            continue
        val = st.session_state.get(key)
        if isinstance(val, list):
            for it in val:
                if isinstance(it, dict):
                    norm = _normalize_candidate(it, page_name)
                    if norm:
                        candidates.append(norm)
        elif isinstance(val, pd.DataFrame) and not val.empty:
            for _, row in val.head(10).iterrows():
                norm = _normalize_candidate(row.to_dict(), page_name)
                if norm:
                    candidates.append(norm)

    deduped: dict[tuple[str, str], dict[str, Any]] = {}
    for c in candidates:
        deduped[(c["page"], c["symbol"])] = c
    return list(deduped.values())


def evaluate_target_progress(
    trades: list[dict[str, Any]],
    tracker_df: pd.DataFrame,
    auto_close_on_target_or_sl: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """
    Checks projected setups against observed prices (last_px / ltp in tracker_df)
    to track whether T1 or T2 or SL has been reached, improving profit/target accuracy visibility.
    """
    if not trades:
        return trades, False

    # Build latest observed price per symbol from tracker_df
    latest_px_by_sym: dict[str, float] = {}
    if not tracker_df.empty and "symbol" in tracker_df.columns:
        sorted_trk = tracker_df.sort_values("recorded_at_ist", ascending=True)
        for _, r in sorted_trk.iterrows():
            sym = str(r.get("symbol") or "").strip()
            px = _safe_float(r.get("ltp"))
            if px <= 0:
                px = _safe_float(r.get("entry"))
            if sym and px > 0:
                latest_px_by_sym[sym] = px

    changed = False
    for t in trades:
        if not isinstance(t, dict):
            continue
        sym = str(t.get("symbol") or "").strip()
        entry = _safe_float(t.get("entry"))
        sl = _safe_float(t.get("sl"))
        t1 = _safe_float(t.get("t1"))
        t2 = _safe_float(t.get("t2"))
        side = str(t.get("side") or "BUY").upper()
        is_short = "SELL" in side or "SHORT" in side

        obs_px = _safe_float(t.get("last_observed_px"))
        if sym in latest_px_by_sym:
            obs_px = latest_px_by_sym[sym]
            if _safe_float(t.get("last_observed_px")) != obs_px:
                t["last_observed_px"] = obs_px
                changed = True

        if obs_px > 0:
            prev_max = _safe_float(t.get("max_seen_px"), obs_px)
            prev_min = _safe_float(t.get("min_seen_px"), obs_px)
            new_max = max(prev_max, obs_px)
            new_min = min(prev_min, obs_px) if prev_min > 0 else obs_px
            if new_max != _safe_float(t.get("max_seen_px")):
                t["max_seen_px"] = new_max
                changed = True
            if new_min != _safe_float(t.get("min_seen_px")):
                t["min_seen_px"] = new_min
                changed = True

        t1_reached = bool(t.get("t1_hit", False))
        t2_reached = bool(t.get("t2_hit", False))
        sl_reached = bool(t.get("sl_hit", False))

        check_px = max(obs_px, _safe_float(t.get("max_seen_px"))) if not is_short else min(obs_px or 1e18, _safe_float(t.get("min_seen_px")) or 1e18)
        adverse_px = min(obs_px or 1e18, _safe_float(t.get("min_seen_px")) or 1e18) if not is_short else max(obs_px, _safe_float(t.get("max_seen_px")))

        if entry > 0 and check_px > 0:
            if not is_short:
                if t2 > 0 and check_px >= t2:
                    t1_reached = True
                    t2_reached = True
                elif t1 > 0 and check_px >= t1:
                    t1_reached = True
            else:
                if t2 > 0 and check_px <= t2:
                    t1_reached = True
                    t2_reached = True
                elif t1 > 0 and check_px <= t1:
                    t1_reached = True

        if entry > 0 and sl > 0 and adverse_px > 0 and not t1_reached:
            if not is_short and adverse_px <= sl:
                sl_reached = True
            elif is_short and adverse_px >= sl:
                sl_reached = True

        if t1_reached != bool(t.get("t1_hit", False)):
            t["t1_hit"] = t1_reached
            changed = True
        if t2_reached != bool(t.get("t2_hit", False)):
            t["t2_hit"] = t2_reached
            changed = True
        if sl_reached != bool(t.get("sl_hit", False)):
            t["sl_hit"] = sl_reached
            changed = True

        if t2_reached:
            proj_state = "T2_TARGET_HIT"
        elif t1_reached:
            proj_state = "T1_TARGET_HIT"
        elif sl_reached:
            proj_state = "SL_BREACHED"
        else:
            proj_state = "PENDING_TARGET"

        if t.get("target_status") != proj_state:
            t["target_status"] = proj_state
            changed = True

        cur_status = str(t.get("status", "OPEN")).upper()
        if auto_close_on_target_or_sl and cur_status in ("OPEN", "AUTO_TRACKED"):
            if t2_reached and t2 > 0:
                t["status"] = "T2_HIT"
                t["exit_price"] = t2
                changed = True
            elif t1_reached and t1 > 0:
                t["status"] = "T1_HIT"
                t["exit_price"] = t1
                changed = True
            elif sl_reached and sl > 0:
                t["status"] = "SL_HIT"
                t["exit_price"] = sl
                changed = True

    return trades, changed


def end_of_page_auto_record(page_name: str) -> None:
    """
    Records page snapshots and projected setups across ALL pages, and evaluates
    whether projected targets (T1/T2) or SL were reached.
    """
    now_ist = _now_ist()
    ts_ist = now_ist.strftime("%Y-%m-%d %H:%M:%S")
    bucket_ist = now_ist.strftime("%Y-%m-%d %H:%M")
    market_open = _is_market_open_ist(now_ist)

    auto_record_enabled = bool(st.session_state.get("auto_record_all_pages", True))
    auto_promote_ledger = bool(st.session_state.get("auto_promote_to_ledger", True))
    auto_close_targets = bool(st.session_state.get("auto_close_on_target_or_sl", False))

    tracker_df = _load_tracker_df()
    existing_keys = set(
        tracker_df["bucket_ist"].astype(str)
        + "|"
        + tracker_df["page"].astype(str)
        + "|"
        + tracker_df["symbol"].astype(str)
    )

    new_tracker_rows: list[dict[str, Any]] = []
    candidates = _collect_page_candidates(page_name) if auto_record_enabled else []

    if candidates:
        for cand in candidates:
            target_page = cand["page"] or page_name
            key = f"{bucket_ist}|{target_page}|{cand['symbol']}"
            if key not in existing_keys:
                existing_keys.add(key)
                new_tracker_rows.append({
                    "recorded_at_ist": ts_ist,
                    "bucket_ist": bucket_ist,
                    "page": target_page,
                    "category": cand["category"],
                    "symbol": cand["symbol"],
                    "ltp": cand["ltp"],
                    "change_pct": cand["change_pct"],
                    "pcr": cand["pcr"],
                    "max_pain": cand["max_pain"],
                    "verdict": cand["verdict"],
                    "strike": cand["strike"],
                    "opt_type": cand["opt_type"],
                    "entry": cand["entry"],
                    "sl": cand["sl"],
                    "t1": cand["t1"],
                    "t2": cand["t2"],
                    "trigger_status": "MARKET_OPEN" if market_open else "OFF_MARKET",
                })
    elif auto_record_enabled and page_name != "App_And_Profit_Analyser":
        visit_sym = f"{page_name}_VISIT"
        key = f"{bucket_ist}|{page_name}|{visit_sym}"
        if key not in existing_keys:
            existing_keys.add(key)
            new_tracker_rows.append({
                "recorded_at_ist": ts_ist,
                "bucket_ist": bucket_ist,
                "page": page_name,
                "category": "PAGE_AUDIT",
                "symbol": visit_sym,
                "ltp": 0.0,
                "change_pct": 0.0,
                "pcr": None,
                "max_pain": None,
                "verdict": "OPEN_LIVE" if market_open else "OPEN_OFF_HOURS",
                "strike": "",
                "opt_type": "",
                "entry": 0.0,
                "sl": 0.0,
                "t1": 0.0,
                "t2": 0.0,
                "trigger_status": "MARKET_OPEN" if market_open else "OFF_MARKET",
            })

    if new_tracker_rows:
        tracker_df = pd.concat([tracker_df, pd.DataFrame(new_tracker_rows)], ignore_index=True)
        _save_tracker_df(tracker_df)

    trades = _load_ledger_trades()
    ledger_changed = False

    if auto_record_enabled and auto_promote_ledger and candidates:
        today_str = now_ist.strftime("%Y-%m-%d")
        max_trades = int(st.session_state.get("max_trades_per_day", 4))
        daily_cap = float(st.session_state.get("daily_max_loss_rs", 5000.0))
        existing_ids = {str(t.get("trade_id", "")) for t in trades}

        for cand in candidates:
            if cand["entry"] <= 0 or cand["sl"] <= 0:
                continue
            trade_id = f"AUTO_{now_ist.strftime('%Y%m%d')}_{cand['page']}_{cand['symbol']}"
            if trade_id in existing_ids:
                continue

            today_active = [
                t for t in trades
                if str(t.get("recorded_at_ist", "")).startswith(today_str)
                and str(t.get("status", "OPEN")).upper() != "SKIPPED"
            ]
            current_risk = sum(
                max(0.0, (_safe_float(t.get("entry")) - _safe_float(t.get("sl"))) * max(_safe_int(t.get("qty"), LOT_SIZE), 1))
                for t in today_active
                if str(t.get("status", "OPEN")).upper() in ("OPEN", "AUTO_TRACKED")
            )
            proj_risk = max(0.0, (cand["entry"] - cand["sl"]) * cand["qty"])
            if len(today_active) >= max_trades:
                break
            if (current_risk + proj_risk) > daily_cap:
                continue

            trades.append({
                "trade_id": trade_id,
                "recorded_at_ist": ts_ist,
                "bucket_ist": bucket_ist,
                "source_page": cand["page"],
                "symbol": cand["symbol"],
                "side": cand["side"],
                "qty": cand["qty"],
                "entry": cand["entry"],
                "sl": cand["sl"],
                "t1": cand["t1"],
                "t2": cand["t2"],
                "last_observed_px": cand["ltp"] or cand["entry"],
                "max_seen_px": max(cand["ltp"], cand["entry"]),
                "min_seen_px": min(cand["ltp"] or cand["entry"], cand["entry"]),
                "t1_hit": False,
                "t2_hit": False,
                "sl_hit": False,
                "target_status": "PENDING_TARGET",
                "status": "AUTO_TRACKED",
                "exit_price": None,
                "notes": cand["notes"],
            })
            existing_ids.add(trade_id)
            ledger_changed = True

    trades, eval_changed = evaluate_target_progress(
        trades=trades,
        tracker_df=tracker_df,
        auto_close_on_target_or_sl=auto_close_targets,
    )
    if ledger_changed or eval_changed:
        _save_ledger_trades(trades, f"Track target hits from {page_name} ({bucket_ist})")
