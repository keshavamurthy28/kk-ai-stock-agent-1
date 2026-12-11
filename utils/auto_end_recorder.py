def record_page_setup(
    page_name: str,
    symbol: str,
    entry: float,
    sl: float,
    t1: float = 0.0,
    t2: float = 0.0,
    qty: int = LOT_SIZE,
    opt_type: str = "",
    side: str = "BUY",
    ltp: float = 0.0,
    pcr: float | None = None,
    max_pain: float | None = None,
    verdict: str = "ACTIVE",
    category: str = "SCANNER",
    notes: str = "",
) -> None:
    """Call from any scanner page whenever a tradeable setup or stock pick is detected."""
    picks_map = st.session_state.setdefault("live_scanner_picks", {})
    if not isinstance(picks_map, dict):
        picks_map = {}
        st.session_state["live_scanner_picks"] = picks_map

    page_list = picks_map.setdefault(page_name, [])
    new_item = {
        "page": page_name,
        "symbol": symbol,
        "side": side,
        "qty": int(qty),
        "ltp": float(ltp or entry),
        "entry": float(entry),
        "sl": float(sl),
        "t1": float(t1),
        "t2": float(t2),
        "opt_type": opt_type.upper(),
        "pcr": pcr,
        "max_pain": max_pain,
        "verdict": verdict,
        "category": category,
        "notes": notes or f"Setup from {page_name}",
    }
    picks_map[page_name] = [
        x for x in page_list if not (isinstance(x, dict) and x.get("symbol") == symbol)
    ] + [new_item]
    end_of_page_auto_record(page_name)
