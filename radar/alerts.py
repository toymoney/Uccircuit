"""Intraday BUY signals only - no information alerts. A signal is sent as exactly 'BUY <SYMBOL> for UC', at most ALERT_MAX_PER_DAY a day,
once per stock, and only when ALL of these hold: sudden surge, volume burst, above ATP, still room to the upper circuit, not already extended.
1) tick_alerts: stocks on the 9:25 list, checked every minute.
2) sweep_alerts: whole market every few minutes, for new stocks that suddenly start running (not on the 9:25 list)."""
from collections import deque
from .config import (GATES, ALERT_SURGE_PCT, ALERT_SURGE_WINDOW_MIN, ALERT_VOL_X, ALERT_MIN_CHG, ALERT_MAX_CHG, ALERT_MIN_ROOM,
                     ALERT_MIN_TURNOVER_CR, ALERT_MAX_PER_DAY, SWEEP_MIN_CHG, SWEEP_RISE_PTS)


def _f(x, default=0.0):
    try:
        x = float(x)
        return x if x == x else default
    except (TypeError, ValueError):
        return default


def _can_send(s, fired):
    return (f"buy:{s}" not in fired and f"pick:{s}" not in fired
            and sum(1 for k in fired if k.startswith("buy:")) < ALERT_MAX_PER_DAY)


def tick_alerts(s, r, dvx, hist, fired, mod):
    """-> [("BUY", "BUY SYM for UC")] or []. dvx = last-minute volume as a multiple of the stock's average minute."""
    ltp, chg, band = _f(r.get("ltp")), _f(r.get("chg_pct")), _f(r.get("band_pct"))
    first = s not in hist
    h = hist.setdefault(s, deque(maxlen=12))
    h.append((mod, ltp))
    if first or ltp < GATES["min_price"] or r.get("at_uc") or not _can_send(s, fired):
        return []
    ref = next((p for m, p in h if mod - m <= ALERT_SURGE_WINDOW_MIN and p > 0), ltp)
    ret = (ltp / ref - 1) * 100
    turnover_cr = _f(r.get("volume")) * ltp / 1e7
    if (band >= 19.5 and ALERT_MIN_CHG <= chg <= ALERT_MAX_CHG and band - chg >= ALERT_MIN_ROOM
            and ret >= ALERT_SURGE_PCT and dvx is not None and _f(dvx) >= ALERT_VOL_X
            and _f(r.get("ltp_vs_atp_pct")) >= 0 and turnover_cr >= ALERT_MIN_TURNOVER_CR):
        fired.add(f"buy:{s}")
        return [("BUY", f"BUY {s} for UC")]
    return []


def sweep_alerts(sn, prev, watch_set, fired):
    """sn = whole-market snapshot DataFrame, prev = {symbol: chg_pct} at the previous sweep (None on the first = baseline only).
    A stock that is not on the 9:25 list and jumps SWEEP_RISE_PTS+ points in one sweep, with the same safety checks. -> (alerts, new_prev)"""
    live = sn[(sn["ltp"] >= GATES["min_price"]) & (sn["volume"] > 0)]
    cur = dict(zip(live["symbol"], live["chg_pct"]))
    out = []
    if prev is None:
        return out, cur
    cand = live[(live["band_pct"] >= 19.5) & (live["chg_pct"] >= max(SWEEP_MIN_CHG, ALERT_MIN_CHG)) & (live["chg_pct"] <= ALERT_MAX_CHG)
                & (live["band_pct"] - live["chg_pct"] >= ALERT_MIN_ROOM) & (live["turnover_cr"] >= ALERT_MIN_TURNOVER_CR)
                & (live["ltp_vs_atp_pct"] >= 0) & (~live["at_uc"].fillna(False).astype(bool))]
    for r in cand.sort_values("chg_pct", ascending=False).itertuples():
        if r.symbol in watch_set or not _can_send(r.symbol, fired):
            continue
        if r.chg_pct - prev.get(r.symbol, r.chg_pct) >= SWEEP_RISE_PTS:       # sudden jump since the last check
            fired.add(f"buy:{r.symbol}")
            out.append(("BUY", f"BUY {r.symbol} for UC"))
    return out, cur
