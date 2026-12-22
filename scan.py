"""Our own version of your Chartink '9:25 intraday buying' scan, built only from Upstox data (no Chartink, no scraping).
Rule (identical to replay.py): 5-min closes c[0] > c[-1] > c[-2] > c[-3] and vol[0] > SMA15(vol)[-1], vol[-1] > SMA15[-2], vol[-2] > SMA15[-3],
on the bars opening 09:25 / 09:20 / 09:15 plus the previous session's last bar. Market cap < 20,000 Cr = everything except Nifty 100 + Midcap 150.
Because it works on 5-minute candles it gives the same answer at 09:31 or at 11:00 - a late start no longer ruins the list."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import pandas as pd
from . import universe
from .config import (SCAN_TOL, SCAN_LATE_MIN_CHG, SCAN_LATE_MAX_CAND, SCAN_MAX_WATCH, EOD_WATCH_N, EOD_MIN_PRICE,
                     EOD_MIN_TURNOVER_CR, EOD_MIN_CHG, EOD_NEAR_HIGH_PCT)
from .replay import _bars, _legs, _clean, MIN_AVG_VOL
from .util import now_ist, log


def pool(eq, bhav, sym2key):
    big = universe.load_large_caps()
    return {s for s in eq["symbol"] if s in sym2key and s not in big and bhav.get(s, {}).get("vol_avg", MIN_AVG_VOL) >= MIN_AVG_VOL}


def candidates(snaps, pool_syms, on_time):
    """Cheap pre-filter from whole-market snapshots, so only a few hundred stocks need candle calls.
    The rule needs prev_close < 09:20 < 09:25 < 09:30 prices, so a stock failing that (with a small tolerance) cannot pass."""
    t = 1 - SCAN_TOL
    if on_time and all(k in snaps for k in ("0920", "0925", "0930")):
        a, b, c = (snaps[k].set_index("symbol") for k in ("0920", "0925", "0930"))
        df = pd.DataFrame({"prev": c["prev_close"], "p20": a["ltp"], "p25": b["ltp"], "p30": c["ltp"]}).dropna()
        df = df[df.index.isin(pool_syms) & (df.prev > 0)]
        keep = (df.p20 > df.prev * t) & (df.p25 > df.p20 * t) & (df.p30 > df.p25 * t)
        return list(df.index[keep])
    s = (snaps.get("0930") if snaps.get("0930") is not None else next(iter(snaps.values()))).set_index("symbol")      # late start: use the latest snapshot
    s = s[s.index.isin(pool_syms) & (s["chg_pct"] >= SCAN_LATE_MIN_CHG)].sort_values("chg_pct", ascending=False)
    return list(s.index[:SCAN_LATE_MAX_CAND])


def _check(up, key, today):
    frm = (today - timedelta(days=8)).strftime("%Y-%m-%d")
    to = (today - timedelta(days=1)).strftime("%Y-%m-%d")
    parts = []
    for fn in (lambda: up.hist_candles(key, "1minute", frm, to), lambda: up.intraday_candles(key)):
        for _ in range(3):
            try:
                x = fn()
                if x is not None and len(x):
                    parts.append(x)
                break
            except Exception:
                pass
    if len(parts) < 2:
        return False
    by = _bars(_clean(pd.concat(parts)))
    return bool(by is not None and _legs(by, today)[0])


def run(up, eq, sym2key, snaps, bhav, on_time=True):
    """-> list of symbols that pass the 09:25 rule, strongest first."""
    today = now_ist().date()
    cands = candidates(snaps, pool(eq, bhav, sym2key), on_time)
    log(f"scan: {len(cands)} candidates to verify on 5-min candles ({'on time' if on_time else 'late start'})")
    with ThreadPoolExecutor(max_workers=8) as ex:
        ok = list(ex.map(lambda s: _check(up, sym2key[s], today), cands))
    passed = [s for s, o in zip(cands, ok) if o]
    ref = (snaps["0930"] if "0930" in snaps else next(iter(snaps.values()))).set_index("symbol")
    chg = {s: float(ref["chg_pct"].get(s, 0) or 0) for s in passed}
    passed.sort(key=lambda s: -chg[s])
    log(f"scan: {len(passed)} stocks pass the 9:25 rule")
    return passed[:SCAN_MAX_WATCH]


def eod_watchlist(sn):
    """Next-day watchlist from the end-of-day snapshot: 20%-band stocks that closed AT the upper circuit, or closed strong
    (up EOD_MIN_CHG%+ and within EOD_NEAR_HIGH_PCT% of the day's high), with real turnover. Locked-at-UC first, then biggest gain."""
    x = sn[(sn["volume"] > 0) & (sn["ltp"] >= EOD_MIN_PRICE) & (sn["band_pct"] >= 19.5) & (sn["turnover_cr"] >= EOD_MIN_TURNOVER_CR)].copy()
    x["uc"] = x["at_uc"].fillna(False).astype(bool)
    strong = x["uc"] | ((x["chg_pct"] >= EOD_MIN_CHG) & (x["ltp"] >= x["high"] * (1 - EOD_NEAR_HIGH_PCT / 100)))
    return list(x[strong].sort_values(["uc", "chg_pct", "turnover_cr"], ascending=False)["symbol"].head(EOD_WATCH_N))
