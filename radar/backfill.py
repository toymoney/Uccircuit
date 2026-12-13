"""Replays every past 9:25 backtest list the Chartink page still shows and measures what happened next.
Builds data/history/dataset.csv (one row per list stock per day) and sends a Telegram report.
Candle-only features (no order book / news in history), entry = price at ~9:32, success = +5% before -2.5%."""
import json, os, sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
import numpy as np
import pandas as pd
from . import chartink, universe, features, review, analysis
from .config import IST, REF_TIME
from .upstox import Upstox
from .util import tg, tg_doc, log, today_str, git_sync

HIST = Path("data/history")


def history_row(date, sym, name, dc_all, mc, band, meta, list_n):
    d = pd.Timestamp(date).date()
    dc = dc_all[dc_all["ts"].dt.date < d] if dc_all is not None else None
    if dc is None or len(dc) < 25 or mc is None or mc.empty:
        return None
    prev, avg20 = float(dc["close"].iloc[-1]), float(dc["volume"].iloc[-20:].mean())
    h, m = [int(x) for x in REF_TIME.split(":")]
    ref_ts = datetime.combine(d, dtime(h, m), tzinfo=IST)
    i = features.intraday_features(mc, ref_ts, avg20)
    if not i:
        return None
    ref_px = i["ref_px"]
    f = dict(date=date, symbol=sym, name=name, list_n=list_n, **features.daily_features(dc, ref_px), **i)
    f.update(prev_close=prev, gain_925=(ref_px / prev - 1) * 100, gap_pct=(i["open_d"] / prev - 1) * 100, band_pct=band)
    ec = mc[mc["ts"] == ref_ts + timedelta(minutes=1)]                    # you can act ~9:32 at the earliest
    entry = float(ec["close"].iloc[0]) if not ec.empty else ref_px
    uc = prev * (1 + band / 100) if band else 0.0
    f.update(entry_px=entry, since_ref_pct=(entry / ref_px - 1) * 100, room_to_uc_925=((uc / ref_px - 1) * 100) if uc else None,
             turnover_cr=i["vol_first10"] * (i["vwap_925"] or ref_px) / 1e7, has_quote=False,
             ck_cap=(meta or {}).get("cap", ""), ck_sector=(meta or {}).get("sector", ""))
    f.update(review.entry_outcome(mc, ref_ts + timedelta(minutes=2), entry, prev, uc))
    return f


def run_backfill(up=None, lists=None):
    up = up or Upstox(os.getenv("UPSTOX_ACCESS_TOKEN", "").strip())
    if not up.check():
        tg("RADAR backfill: Upstox token invalid/expired - refresh the secret and run it again."); sys.exit(1)
    HIST.mkdir(parents=True, exist_ok=True)
    lists = lists if lists is not None else chartink.fetch_history()
    sp = HIST / "lists.json"
    store = json.load(open(sp)) if sp.exists() else {}
    for date, bucket in lists.items():
        syms, _ = chartink.extract_symbols(bucket)
        store[date] = dict(symbols=syms, meta=chartink.extract_meta(bucket, syms))
    for p in sorted(Path("data").glob("20*/chartink_list.json")):         # lists recorded by the daily job count too
        j = json.load(open(p))
        if p.parent.name not in store and j.get("valid"):
            store[p.parent.name] = dict(symbols=j["valid"], meta=j.get("meta", {}))
    json.dump(store, open(sp, "w"))
    dp = HIST / "dataset.csv"
    old = pd.read_csv(dp) if dp.exists() else pd.DataFrame()
    have = set(old["date"]) if len(old) else set()
    todo = sorted(d for d in store if d not in have and d < today_str())
    log(f"backfill: {len(store)} days known, {len(todo)} new")
    new_rows = []
    if todo:
        eq_all, eq, _ = universe.split_instruments(up.instruments())
        sym2key, sym2name = dict(zip(eq_all.symbol, eq_all.key)), dict(zip(eq_all.symbol, eq_all.name))
        syms = sorted({s for d in todo for s in store[d]["symbols"] if s in sym2key})
        q = up.quotes([sym2key[s] for s in syms])
        band = {s: q.get(sym2key[s], {}).get("band_pct", 0.0) for s in syms}
        frm = (pd.Timestamp(todo[0]) - timedelta(days=420)).strftime("%Y-%m-%d")
        to = (pd.Timestamp(today_str()) - timedelta(days=1)).strftime("%Y-%m-%d")

        def daily(s):
            try:
                return s, up.day_candles(sym2key[s], frm, to)
            except Exception:
                return s, None

        def minute(task):
            d, s = task
            try:
                mc = up.hist_candles(sym2key[s], "1minute", d, d)
                if mc.empty:
                    mc = up.hist_candles(sym2key[s], "1minute", (pd.Timestamp(d) - timedelta(days=1)).strftime("%Y-%m-%d"), d)
                return task, mc[mc["ts"].dt.date == pd.Timestamp(d).date()]
            except Exception:
                return task, None

        with ThreadPoolExecutor(max_workers=6) as ex:
            dcs = dict(ex.map(daily, syms))
            tasks = [(d, s) for d in todo for s in store[d]["symbols"] if s in sym2key]
            mcs = dict(ex.map(minute, tasks))
        for d in todo:
            n = len([s for s in store[d]["symbols"] if s in sym2key])
            for s in store[d]["symbols"]:
                if s in sym2key:
                    r = history_row(d, s, sym2name.get(s, ""), dcs.get(s), mcs.get((d, s)), band.get(s, 0.0), store[d]["meta"].get(s), n)
                    if r:
                        new_rows.append(r)
    df = pd.concat([old, pd.DataFrame(new_rows)], ignore_index=True) if new_rows else old
    if df.empty or df["date"].nunique() < 2:
        tg(f"RADAR backfill: only {df['date'].nunique() if len(df) else 0} usable day(s) of history so far - need at least 2. The daily job keeps adding days."); return
    df.to_csv(dp, index=False)
    rep = analysis.report(df)
    rep["features"].to_csv(HIST / "feature_auc.csv", index=False)
    rep["per_day"].to_csv(HIST / "per_day.csv", index=False)
    rep["loo_picks"].to_csv(HIST / "loo_picks.csv", index=False)
    (HIST / "report.txt").write_text(rep["text"])
    tg(rep["text"])
    tg_doc(HIST / "feature_auc.csv", "feature strength (history)")
    tg_doc(HIST / "per_day.csv", "winners per day")
    git_sync(f"{today_str()} history backfill")


if __name__ == "__main__":
    run_backfill()
