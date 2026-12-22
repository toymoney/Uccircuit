"""Live alerts while the day is being tracked.
1) tick_alerts: for the stocks on the 9:25 list, checked every minute (sudden surge, volume burst, +10% / +15% milestones).
2) sweep_alerts: a whole-market check every few minutes for NEW movers that were not on the 9:25 list.
Pure functions: they only read data and return messages; main.track() sends them and keeps the 'fired' set so nothing repeats."""
from collections import deque
from .config import (GATES, ALERT_SURGE_PCT, ALERT_SURGE_WINDOW_MIN, ALERT_MIN_BAND, ALERT_VOL_X,
                     SWEEP_MIN_CHG, SWEEP_RISE_PTS, SWEEP_MIN_TURNOVER_CR, SWEEP_MAX_PER_RUN)


def _f(x, default=0.0):
    try:
        x = float(x)
        return x if x == x else default
    except (TypeError, ValueError):
        return default


def tick_alerts(s, r, dvx, hist, fired, mod):
    """s = symbol, r = live quote dict, dvx = last-minute volume as multiple of the stock's average minute,
    hist = {symbol: deque of (minute_of_day, ltp)}, fired = set of keys already sent, mod = minute of day.
    Returns a list of (kind, text)."""
    ltp, chg, band = _f(r.get("ltp")), _f(r.get("chg_pct")), _f(r.get("band_pct"))
    first = s not in hist
    h = hist.setdefault(s, deque(maxlen=12))
    h.append((mod, ltp))
    out = []
    if ltp <= 0:
        return out
    ref = next((p for m, p in h if mod - m <= ALERT_SURGE_WINDOW_MIN and p > 0), ltp)
    ret = (ltp / ref - 1) * 100
    at_uc = bool(r.get("at_uc"))
    room = band - chg
    tail = f"LTP {ltp}, day {chg:+.1f}%"

    def fire(key, kind, head):
        if key not in fired:
            fired.add(key)
            out.append((kind, f"{head} | {tail}"))

    if band >= 19.5:                                      # milestones only where +15-20% is really possible
        for lvl in (10, 15):
            key = f"ms{lvl}:{s}"
            if chg >= lvl and not at_uc:
                if first:
                    fired.add(key)                        # already past it when tracking began: the 9:25 report covered it
                else:
                    fire(key, f"+{lvl}%", f"{s} +{lvl}% today")
    if first or at_uc or ltp < GATES["min_price"]:
        return out
    if band >= ALERT_MIN_BAND and chg >= 2 and ret >= ALERT_SURGE_PCT:
        fire(f"surge:{s}:{mod // 15}", "SURGE", f"SURGE {s} {ret:+.1f}% in {ALERT_SURGE_WINDOW_MIN}m")
    if dvx is not None and _f(dvx) >= ALERT_VOL_X and ret >= 0.8 and band >= ALERT_MIN_BAND:
        fire(f"vol:{s}:{mod // 15}", "VOLUME BURST", f"VOLUME {s} {dvx}x avg, price {ret:+.1f}%")
    return out


def sweep_alerts(sn, prev, watch_set, fired):
    """sn = whole-market snapshot DataFrame, prev = {symbol: chg_pct} from the previous sweep (None on the first = baseline only).
    Returns (list of (kind, text), new_prev)."""
    live = sn[(sn["ltp"] >= GATES["min_price"]) & (sn["volume"] > 0)]
    cur = dict(zip(live["symbol"], live["chg_pct"]))
    out = []
    if prev is None:
        return out, cur
    cand = live[(live["band_pct"] >= 19.5) & (live["turnover_cr"] >= SWEEP_MIN_TURNOVER_CR)
                & (~live["at_uc"].fillna(False).astype(bool)) & (live["chg_pct"] >= SWEEP_MIN_CHG)]
    for r in cand.sort_values("chg_pct", ascending=False).itertuples():
        if r.symbol in watch_set:
            continue
        p = prev.get(r.symbol, 0.0)
        crossed15 = p < 15 <= r.chg_pct
        if not (p < SWEEP_MIN_CHG or r.chg_pct - p >= SWEEP_RISE_PTS or crossed15):
            continue
        key = f"new15:{r.symbol}" if crossed15 else f"new:{r.symbol}:{int(r.chg_pct // 5)}"
        if key in fired:
            continue
        fired.add(key)
        out.append(("NEW MOVER", f"NEW {r.symbol} {r.chg_pct:+.1f}% | LTP {r.ltp}"))
        if len(out) >= SWEEP_MAX_PER_RUN:
            break
    return out, cur
