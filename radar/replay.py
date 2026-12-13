"""Rebuild your Chartink scan for PAST days from Upstox 1-minute candles (the backtest page only keeps ~2 sessions).
Rule replicated: 5-min closes c[0]>c[-1]>c[-2]>c[-3] and volume[0]>SMA15(vol)[-1], vol[-1]>SMA15[-2], vol[-2]>SMA15[-3],
bars opening 09:25 / 09:20 / 09:15 and the previous session's last bar. Market cap < 20,000 Cr is approximated by dropping
Nifty 100 + Midcap 150 members. The result is checked against the real lists the backtest page still holds."""
import json, os, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
import numpy as np
import pandas as pd
from . import universe, analysis, backfill
from .config import IST
from .upstox import Upstox
from .util import tg, tg_doc, log, today_str, git_sync

HIST = Path("data/history")
REPLAY_DAYS = int(os.getenv("REPLAY_DAYS", "40"))   # trading days to rebuild; calendar look-back is derived from this
MIN_AVG_VOL = 30000         # skip stocks that never trade enough to matter (6-day average shares)


def _clean(mc):
    """Always a time-sorted frame with a real tz-aware 'ts' column (empty windows turn it into text otherwise)."""
    if mc is None or len(mc) == 0 or "ts" not in mc:
        return pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"])
    mc = mc.copy()
    mc["ts"] = pd.to_datetime(mc["ts"], utc=True).dt.tz_convert(IST)
    return mc.drop_duplicates("ts").sort_values("ts").reset_index(drop=True)


def five_min(mc):
    mc = _clean(mc)
    if mc.empty:
        return pd.DataFrame(columns=["ts", "close", "volume"])
    g = mc.set_index("ts").groupby(pd.Grouper(freq="5min", origin="start_day"))
    b = pd.DataFrame({"close": g["close"].last(), "volume": g["volume"].sum()}).dropna(subset=["close"]).reset_index()
    return b[b["volume"] >= 0]


def _legs(by, d):
    """-> (passed, why_not) for the 09:25 bar on date d. by = 5-min bars indexed by ts with a sma15 column."""
    t = lambda hh, mm: pd.Timestamp(datetime.combine(d, dtime(hh, mm), tzinfo=IST))
    try:
        b0, b1, b2 = by.loc[t(9, 25)], by.loc[t(9, 20)], by.loc[t(9, 15)]
    except KeyError:
        return False, "a 09:15/09:20/09:25 bar is missing (no trades in that 5 minutes)"
    prev = by[by.index < t(9, 15)]
    if prev.empty:
        return False, "no previous session in the data window"
    b3 = prev.iloc[-1]
    checks = [(b0.close > b1.close, f"09:25 close {b0.close:g} not above 09:20 close {b1.close:g}"),
              (b1.close > b2.close, f"09:20 close {b1.close:g} not above 09:15 close {b2.close:g}"),
              (b2.close > b3.close, f"09:15 close {b2.close:g} not above previous close {b3.close:g}"),
              (b0.volume > b1.sma15, f"09:25 volume {b0.volume:g} not above SMA15 {b1.sma15:.0f}"),
              (b1.volume > b2.sma15, f"09:20 volume {b1.volume:g} not above SMA15 {b2.sma15:.0f}"),
              (b2.volume > b3.sma15, f"09:15 volume {b2.volume:g} not above SMA15 {b3.sma15:.0f}")]
    for ok, why in checks:
        if not bool(ok):
            return False, why
    return True, ""


def _bars(mc):
    b = five_min(mc)
    if len(b) < 20:
        return None
    b["sma15"] = b["volume"].rolling(15, min_periods=15).mean()
    return b.set_index("ts")


def scan_dates(mc):
    """Dates on which the 3-rising-bars + volume rule passed at the 09:25 bar."""
    by = _bars(mc)
    if by is None:
        return []
    return [d.strftime("%Y-%m-%d") for d in sorted(set(by.index.date)) if _legs(by, d)[0]]


def minute_windows(up, key, frm, to, step=27):
    parts, cur = [], pd.Timestamp(frm)
    end = pd.Timestamp(to)
    while cur <= end:
        e = min(cur + timedelta(days=step), end)
        try:
            parts.append(up.hist_candles(key, "1minute", cur.strftime("%Y-%m-%d"), e.strftime("%Y-%m-%d")))
        except Exception:
            pass
        cur = e + timedelta(days=1)
    parts = [p for p in parts if len(p)]
    return _clean(pd.concat(parts)) if parts else _clean(None)


def run_replay(up=None, n_days=REPLAY_DAYS, symbols=None):
    up = up or Upstox(os.getenv("UPSTOX_ACCESS_TOKEN", "").strip())
    if not up.check():
        tg("RADAR replay: Upstox token invalid/expired - refresh the secret and run it again."); sys.exit(1)
    HIST.mkdir(parents=True, exist_ok=True)
    eq_all, eq, _ = universe.split_instruments(up.instruments())
    sym2key, sym2name = dict(zip(eq_all.symbol, eq_all.key)), dict(zip(eq_all.symbol, eq_all.name))
    big = universe.load_large_caps()
    bhav = universe.load_bhav()
    pool = [s for s in (symbols or eq["symbol"]) if s not in big and bhav.get(s, {}).get("vol_avg", MIN_AVG_VOL) >= MIN_AVG_VOL and s in sym2key]
    to = (pd.Timestamp(today_str()) - timedelta(days=1)).strftime("%Y-%m-%d")
    frm = (pd.Timestamp(to) - timedelta(days=int(n_days * 1.5) + 4)).strftime("%Y-%m-%d")
    log(f"replay: {len(pool)} stocks (dropped {len(big)} large caps), {frm} -> {to}")

    failed = []

    def one(s):
        try:                                   # one bad stock must never stop the whole run
            mc = minute_windows(up, sym2key[s], frm, to)
            dates = scan_dates(mc)
            return s, dates, {d: mc[mc["ts"].dt.date == pd.Timestamp(d).date()] for d in dates}
        except Exception as e:
            failed.append(f"{s}: {type(e).__name__}")
            return s, [], {}

    flagged, minute = {}, {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for n, (s, dates, mcs) in enumerate(ex.map(one, pool), 1):
            if n % 200 == 0:
                log(f"replay progress: {n}/{len(pool)} stocks, {sum(len(v) for v in flagged.values())} stock-days matched so far")
            for d in dates:
                flagged.setdefault(d, []).append(s)
                minute[(d, s)] = mcs[d]
    if failed:
        log(f"replay: {len(failed)} stocks skipped ({failed[:5]})")
    days = sorted(flagged)[-n_days:]
    log(f"replay: {len(days)} days with matches, {sum(len(flagged[d]) for d in days)} stock-days")
    syms = sorted({s for d in days for s in flagged[d]})
    q = up.quotes([sym2key[s] for s in syms])
    band = {s: q.get(sym2key[s], {}).get("band_pct", 0.0) for s in syms}
    dfrm = (pd.Timestamp(days[0]) - timedelta(days=420)).strftime("%Y-%m-%d") if days else frm

    def daily(s):
        for k in range(3):                                   # transient API errors must not silently drop a stock
            try:
                return s, up.day_candles(sym2key[s], dfrm, to)
            except Exception:
                time.sleep(1.5 * (k + 1)) if not os.getenv("RADAR_SIM") else None
        return s, None

    with ThreadPoolExecutor(max_workers=8) as ex:
        dcs = dict(ex.map(daily, syms))
    rows, dropped = [], {"daily history missing/short": 0, "no minute candles": 0, "other": 0}
    for d in days:
        for s in flagged[d]:
            if dcs.get(s) is None or len(dcs[s]) < 25:
                dropped["daily history missing/short"] += 1; continue
            if minute.get((d, s)) is None or len(minute[(d, s)]) == 0:
                dropped["no minute candles"] += 1; continue
            r = backfill.history_row(d, s, sym2name.get(s, ""), dcs.get(s), minute.get((d, s)), band.get(s, 0.0), {}, len(flagged[d]))
            if r:
                rows.append(r)
            else:
                dropped["other"] += 1
    df = pd.DataFrame(rows)
    if df.empty or df["date"].nunique() < 2:
        tg("RADAR replay: could not rebuild enough days from Upstox history."); return
    df.to_csv(HIST / "replay_dataset.csv", index=False)
    # how close is the rebuilt list to the REAL Chartink lists we still have?
    check = []
    sp = HIST / "lists.json"
    real = json.load(open(sp)) if sp.exists() else {}
    for d, v in sorted(real.items()):
        rs, ps = set(v["symbols"]), set(flagged.get(d, []))
        if rs:
            check.append(f"{d}: real {len(rs)}, rebuilt {len(ps)}, in both {len(rs & ps)} ({len(rs & ps) / len(rs):.0%} of real list found)")
            miss = []
            for s in sorted(rs - ps)[:14]:                   # why was each real name not rebuilt?
                if s not in sym2key:
                    why = "not an Upstox equity"
                elif s in big:
                    why = "dropped as Nifty100/Midcap150 (market-cap stand-in)"
                elif bhav.get(s, {}).get("vol_avg", MIN_AVG_VOL) < MIN_AVG_VOL:
                    why = f"avg volume below {MIN_AVG_VOL}"
                else:
                    try:
                        why = _legs(_bars(minute_windows(up, sym2key[s], (pd.Timestamp(d) - timedelta(days=6)).strftime("%Y-%m-%d"), d)), pd.Timestamp(d).date())[1] or "rule passes on re-check"
                    except Exception:
                        why = "could not re-check"
                miss.append(f"{s} ({why})")
            if miss:
                check.append("  missed: " + "; ".join(miss))
    rep = analysis.report(df)
    rep["features"].to_csv(HIST / "replay_feature_auc.csv", index=False)
    rep["per_day"].to_csv(HIST / "replay_per_day.csv", index=False)
    rep["ev"].to_csv(HIST / "replay_expected_return.csv", index=False)
    text = (f"REPLAY (lists rebuilt from Upstox candles, approximate; {len(pool)} stocks scanned, {len(failed)} skipped)\n"
            f"Rows kept {len(df)} of {sum(len(flagged[d]) for d in days)} matched stock-days; dropped: {dropped}\n") + "\n".join(check or ["No real Chartink lists stored to compare against yet."]) + "\n" + rep["text"]
    (HIST / "replay_report.txt").write_text(text)
    tg(text)
    tg_doc(HIST / "replay_feature_auc.csv", "feature strength (replay)")
    tg_doc(HIST / "replay_per_day.csv", "winners per day (replay)")
    tg_doc(HIST / "replay_expected_return.csv", "expected return per target/stop setting (replay)")
    git_sync(f"{today_str()} replay history")


if __name__ == "__main__":
    run_replay()
