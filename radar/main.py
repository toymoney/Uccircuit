"""Modes: morning (record + pick), eod (outcomes + review), check (connectivity self-test)."""
import argparse, json, os, sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import numpy as np
import pandas as pd
from . import chartink, events, universe, features, scoring, review
from .config import *
from .upstox import Upstox, TokenError
from .util import now_ist, today_str, at, past, wait_until, day_dir, log, tg, tg_doc, git_sync
import time as _t


def save_csv(df, path):
    df.to_csv(path, index=False, compression="gzip" if str(path).endswith(".gz") else None)


def append_csv(path, rows):
    if not rows:
        return
    df = pd.DataFrame(rows)
    df.to_csv(path, mode="a", header=not os.path.exists(path), index=False)


def market_open_today(up, eq_key="NSE_INDEX|Nifty 50"):
    q = up.quotes([eq_key])
    for v in q.values():
        return today_str().replace("-", "") in str(v.get("ltt", "")).replace("-", "") or v["volume"] > 0 or v["ltp"] > 0 and v["chg_pct"] != 0
    return False


def assemble(sym, name, s1, now, dc, mc, ref_ts, sec, bhav, ev):
    """Merge every direction into one flat record for a stock."""
    f = dict(date=today_str(), symbol=sym, name=name)
    src = now or s1 or {}
    prev = (s1 or now or {}).get("prev_close", 0)
    d = features.daily_features(dc, None) if dc is not None else {}
    avg20 = d.get("avg_vol_20d", 0)
    i = features.intraday_features(mc, ref_ts, avg20) if mc is not None else {}
    ref_px = i.get("ref_px") or (s1 or {}).get("ltp", 0)
    if dc is not None and ref_px:                      # recompute the ref-dependent daily fields
        d = features.daily_features(dc, ref_px)
    f.update(d); f.update(i)
    f["ref_px"], f["prev_close"] = ref_px, prev
    f["gain_925"] = round((ref_px / prev - 1) * 100, 2) if prev and ref_px else np.nan
    f["gap_pct"] = (s1 or now or {}).get("gap_pct", np.nan)
    uc = src.get("uc", 0)
    f["band_pct"] = src.get("band_pct", 0)
    f["room_to_uc_925"] = round((uc / ref_px - 1) * 100, 2) if uc and ref_px else None
    f["has_quote"] = bool(s1 or now)
    for k in ("atp", "buy_qty", "sell_qty", "ba_ratio", "bid5_qty", "ask5_qty", "bid5_orders", "ask5_orders",
              "spread_pct", "ltp_vs_atp_pct"):
        f[k if k != "ba_ratio" else "ba_ratio_925"] = (s1 or now or {}).get(k, np.nan)
    f["turnover_cr"] = round(f.get("vol_first10", 0) * (f.get("vwap_925") or ref_px or 0) / 1e7, 3)
    f["now_ltp"] = (now or {}).get("ltp", np.nan)
    f["since_ref_pct"] = round((f["now_ltp"] / ref_px - 1) * 100, 2) if ref_px and now and now.get("ltp") else 0.0
    f.update(sec); f.update(bhav or {}); f.update(ev or {})
    if f.get("price_band_nse") is not None and not pd.isna(f.get("price_band_nse")):      # NSE's own band is authoritative
        f["band_mismatch"] = bool(f["band_pct"] and f["price_band_nse"] and f["band_pct"] != f["price_band_nse"])
        f["band_pct"] = f["price_band_nse"]
    if f.get("sector") in (None, "UNKNOWN") and f.get("nse_sector"):
        f["sector"] = f["nse_sector"]
    iss = f.get("issued_size") or 0
    f["mcap_cr"] = round(iss * ref_px / 1e7, 1) if iss and ref_px else np.nan
    f["float_traded_pct"] = round(f.get("vol_first10", 0) / iss * 100, 3) if iss else np.nan
    return f


def _mark(d, name):
    (d / name).write_text(now_ist().isoformat())


def _empty_rep():
    """Typed empty replica-scan frame (object-dtype empties break boolean filtering)."""
    return pd.DataFrame({"symbol": pd.Series(dtype=str), "passed": pd.Series(dtype=bool),
                         "rise3": pd.Series(dtype=bool), "vol_ratio": pd.Series(dtype=float)})


def run_morning(up=None):
    """Wrapper: idempotent + resumable. 'morning_done.txt' is written on every normal exit (including holiday /
    no-list); a crash or timeout leaves it absent, so the watchdog restarts the job and the body resumes from the files."""
    up = up or Upstox(os.getenv("UPSTOX_ACCESS_TOKEN", "").strip())
    date, d = today_str(), day_dir()
    if (d / "morning_done.txt").exists() and os.getenv("RADAR_FORCE") != "1":
        log("morning already completed today"); return
    if not up.check():
        tg("RADAR: Upstox token invalid/expired - no data today. Refresh the UPSTOX_ACCESS_TOKEN secret (the watchdog retries automatically).")
        sys.exit(1)
    real, mk = not os.getenv("RADAR_SIM"), d / "morning_started.txt"
    if os.getenv("GITHUB_EVENT_NAME") == "schedule" and real:
        if past(SCHEDULE_LATE_LIMIT):
            log("scheduled start is late - leaving it to the watchdog"); return
        if mk.exists():
            log("another run already started today - exiting"); return
    if not mk.exists():
        mk.write_text(now_ist().isoformat())
        git_sync(f"{date} morning started")
    try:
        _morning(up, d, date)
        _mark(d, "morning_done.txt")
    finally:
        git_sync(f"{date} morning save")


def _morning(up, d, date):
    eq_all, eq, idx = universe.split_instruments(up.instruments())
    sym2key, sym2name = dict(zip(eq_all.symbol, eq_all.key)), dict(zip(eq_all.symbol, eq_all.name))
    wait_until("09:16:30")
    if not market_open_today(up):
        tg(f"RADAR {date}: market looks closed (no live Nifty data). Nothing recorded.")
        return
    sector_map = universe.load_sector_map()
    bhav = universe.load_bhav()
    log(f"universe: {len(eq)} equities, {len(idx)} indices, sectors mapped: {len(sector_map)}, bhav: {len(bhav)}")

    # ---- 1) whole-market snapshots at the three bar closes (skipped if already on disk = resume) ----
    snaps, late_max = {}, 0
    for t in SNAP_TIMES[:3]:                      # 09:20:10, 09:25:10, 09:30:10 (= reference state)
        lab = t[:5].replace(":", "")
        fpath = d / f"universe_{lab}.csv.gz"
        if fpath.exists():
            s1 = snaps[lab] = pd.read_csv(fpath)
            late_max = max(late_max, int(s1["late_sec"].max()) if "late_sec" in s1 else 0)
            b, sec1 = universe.breadth(s1, lab), universe.sector_stats(s1, sector_map)
            continue
        wait_until(t)
        late = 0 if os.getenv("RADAR_SIM") else max(0, int((now_ist() - at(t)).total_seconds()))
        late_max = max(late_max, late)
        s1 = snaps[lab] = universe.snapshot(up, eq, lab)
        s1["late_sec"] = late
        save_csv(s1, fpath)
        save_csv(universe.snapshot(up, idx, lab), d / f"indices_{lab}.csv")
        b = universe.breadth(s1, lab); b["late_sec"] = late
        append_csv(d / "breadth.csv", [b])
        sec1 = universe.sector_stats(s1, sector_map)
        save_csv(sec1, d / f"sectors_{lab}.csv")
    s1_by_sym = s1.set_index("symbol").to_dict("index")
    rep = universe.replica_scan(snaps, bhav, REPLICA_MIN_VOL) if len(snaps) == 3 and late_max <= LATE_SNAP_TOLERANCE else _empty_rep()
    save_csv(rep[rep["rise3"]], d / "replica_scan_0930.csv")
    rep_pass = rep[rep["passed"]].sort_values("vol_ratio", ascending=False)
    rep_syms = [x for x in rep_pass["symbol"] if x in sym2key]
    git_sync(f"{date} market snapshots")

    fp, pp = d / "features_0925.csv", d / "pick.json"
    if fp.exists() and pp.exists():               # resumed after the list + features were already produced
        feat = pd.read_csv(fp)
        watch = feat["symbol"].tolist()
        pk = json.load(open(pp))
        best = dict(symbol=pk["pick"], now_ltp=pk.get("now_px")) if pk.get("pick") else None
        avg = dict(zip(feat["symbol"], feat["avg_vol_20d"].fillna(0))) if "avg_vol_20d" in feat else {}
        log(f"resuming: features for {len(watch)} stocks already recorded")
    else:
        watch, candles, best = _list_and_features(up, d, date, sym2key, sym2name, s1_by_sym, sec1, sector_map, bhav, rep_syms, late_max, b)
        if watch is None:
            return
        avg = {s: (features.daily_features(candles[s][0], None).get("avg_vol_20d", 0) if candles[s][0] is not None else 0) for s in watch}
    track(up, d, watch, sym2key, avg, best, eq, sector_map)


def _list_and_features(up, d, date, sym2key, sym2name, s1_by_sym, sec1, sector_map, bhav, rep_syms, late_max, b):
    # ---- 2) Chartink 9:25 row (free plan: may arrive late); a list already on disk is reused ----
    lp = d / "chartink_list.json"
    res = None
    if lp.exists() and (d / "chartink_raw_bucket.json").exists():
        old = json.load(open(lp))
        res = dict(label=old.get("label"), found_at=old.get("found_at", "earlier run"), polls=old.get("polls", 0),
                   bucket=json.load(open(d / "chartink_raw_bucket.json")), diag=old.get("diag", {}))
    else:
        res = chartink.poll_925(CHARTINK_POLL_START, CHARTINK_FALLBACK_AFTER if REPLICA_FALLBACK_PICK else CHARTINK_DEADLINE)
    fallback = res is None
    if fallback and not (REPLICA_FALLBACK_PICK and rep_syms):
        tg(f"RADAR {date}: the Chartink BACKTEST 9:25 row did not appear by {CHARTINK_FALLBACK_AFTER if REPLICA_FALLBACK_PICK else CHARTINK_DEADLINE}. "
           f"No pick today (the live page and our own scan are not used). Market data is recorded; EOD will fetch the row for the review.")
        return None, None, None
    if res:
        syms, dropped = chartink.extract_symbols(res["bucket"])
        valid = [s for s in syms if s in sym2key]
        unmatched = [s for s in syms if s not in sym2key]
        ck_meta = chartink.extract_meta(res["bucket"], valid)
        json.dump(dict(label=res["label"], found_at=res["found_at"], polls=res["polls"], parsed=syms, valid=valid, unmatched=unmatched,
                       dropped_tokens=dropped, meta=ck_meta, diag=res["diag"]), open(lp, "w"), indent=1)
        json.dump(res["bucket"], open(d / "chartink_raw_bucket.json", "w"))
    else:
        syms, valid, unmatched, ck_meta = [], [], [], {}
        res = dict(found_at="NOT FOUND - using own scan", polls=0)
    extras = [x for x in rep_syms if x not in valid][: (REPLICA_FALLBACK_N if fallback else REPLICA_EXTRA_N)]
    watch = valid + extras
    src = {x: ("both" if x in set(rep_syms) else "chartink") for x in valid}
    src.update({x: "replica" for x in extras})
    log(f"chartink: {len(valid)} valid of {len(syms)} parsed; own scan: {len(rep_syms)} pass; tracking {len(watch)}")

    # ---- 3) every direction for each tracked stock --------------------------
    ref_ts = at(REF_TIME)
    today, y = now_ist().date(), (now_ist().date() - timedelta(days=1)).strftime("%Y-%m-%d")
    frm = (today - timedelta(days=400)).strftime("%Y-%m-%d")

    def fetch(sym):
        k = sym2key[sym]
        try:
            dc = up.day_candles(k, frm, y)
        except Exception:
            dc = None
        try:
            mc = up.intraday_candles(k)
        except Exception:
            mc = None
        return sym, dc, mc

    with ThreadPoolExecutor(max_workers=6) as ex:
        candles = {s: (dc, mc) for s, dc, mc in ex.map(fetch, watch)}
    ev_sum, ev_raw, ev_status = events.gather_all(watch, sym2name)
    json.dump(ev_raw, open(d / "events_raw.json", "w"), default=str)
    now_q = up.quotes([sym2key[s] for s in watch])
    now_by_sym = {s: now_q.get(sym2key[s]) for s in watch}
    sec_idx = sec1.set_index("sector").to_dict("index") if not sec1.empty else {}
    rows = []
    for s in watch:
        dc, mc = candles[s]
        sec_name = sector_map.get(s) or (ck_meta.get(s) or {}).get("sector") or "UNKNOWN"
        sec = dict(sector=sec_name, ck_sector=(ck_meta.get(s) or {}).get("sector", ""), ck_cap=(ck_meta.get(s) or {}).get("cap", ""),
                   sector_median_chg=sec_idx.get(sec_name, {}).get("median_chg", np.nan),
                   sector_rank=sec_idx.get(sec_name, {}).get("rank", np.nan))
        f = assemble(s, sym2name.get(s, ""), s1_by_sym.get(s), now_by_sym.get(s), dc, mc, ref_ts, sec, bhav.get(s), ev_sum.get(s))
        f["source"], f["eligible"] = src[s], bool(src[s] != "replica" or fallback)
        e = scoring.evaluate(f)
        rows.append({**f, **e, **{f"pt_{k}": v for k, v in e["parts"].items()}})
    feat = pd.DataFrame(rows).drop(columns=["parts"])
    feat["list_sector_n"] = feat.groupby("ck_sector")["symbol"].transform("count").where(feat["ck_sector"] != "", np.nan)
    for r, n in zip(rows, feat["list_sector_n"]):
        r["list_sector_n"] = n
    feat = feat.sort_values(["passed", "score"], ascending=False)
    save_csv(feat, d / "features_0925.csv")
    best, ranked = scoring.pick([r for r in rows if r["eligible"]])
    json.dump(dict(pick=best["symbol"] if best else None, ref_px=best["ref_px"] if best else None,
                   now_px=best["now_ltp"] if best else None, ranked=[r["symbol"] for r in ranked[:5]], fallback=fallback),
              open(d / "pick.json", "w"))
    tg(morning_message(res, valid, syms, unmatched, b, best, ranked, rows, ev_status, rep_syms, fallback, ck_meta, late_max))
    git_sync(f"{date} list + features")
    return watch, candles, best


def morning_message(res, valid, parsed, unmatched, b, best, ranked, rows, st, rep_syms=(), fallback=False, ck_meta=None, late_sec=0):
    ov = len(set(valid) & set(rep_syms))
    cl = {}
    for v in (ck_meta or {}).values():
        if v.get("sector"):
            cl[v["sector"]] = cl.get(v["sector"], 0) + 1
    theme = ", ".join(f"{k} {n}" for k, n in sorted(cl.items(), key=lambda kv: -kv[1])[:3])
    L = [f"RADAR {today_str()} | Chartink BACKTEST row '{res.get('label') or 'n/a'}' (the 9:25-9:30 candle), found {res['found_at']}" + (f" (poll #{res['polls']})" if res.get("polls") else ""),
         f"Chartink list {len(valid)} ({len(parsed)} parsed, {len(unmatched)} unmatched) | own scan {len(rep_syms)} | overlap {ov}" + ("  ** FALLBACK: picking from own scan **" if fallback else ""),
         f"Themes in list: {theme or 'n/a'}" + (f" | unmatched: {', '.join(unmatched[:6])}" if unmatched else ""),
         f"Market: {b['traded']} traded of {b['instruments']}, up {b['up']} / down {b['down']}, UC {b['at_uc']}, >=10% {b['ge10']}, 20%-band {b['band20']}",
         f"Sources ok: news {st['news_ok']}/{st['n']}, NSE filings {st['nse_ok']}/{st['n']}, NSE quote {st.get('nsq_ok', 0)}/{st['n']}" + (" (blocked by NSE - band/sector use Upstox + Chartink)" if len(st.get("nsq_err", [])) >= 3 and not st.get("nsq_ok") else ""), ""]
    if late_sec > LATE_SNAP_TOLERANCE:
        L.insert(1, f"** run started late: snapshots {late_sec}s after schedule - own scan skipped; ATP / bid-ask / gap fields are NOT 9:30 values **")
    if best:
        L += [f"PICK (experimental): {best['symbol']}  score {best['score']}",
              f"{REF_TIME} px {best['ref_px']} | now {best['now_ltp']} ({best['since_ref_pct']:+.1f}% since) | gain at {REF_TIME} {best['gain_925']}% | band {best['band_pct']}% | room to UC {best['room_to_uc_925']}%",
              f"vol first10 {best['vol_ratio_925']}x avg-day | max 1-min spike {best['max_1m_ratio']}x | CLV {best['clv_925']} | LTP vs ATP {best['ltp_vs_atp_pct']}% | bid/ask {best['ba_ratio_925']}",
              f"sector {best['sector']} (rank {best['sector_rank']}) | news: {best['headlines'] or 'none found'}",
              f"alerts only: +{TARGET_PCT}% / {STOP_PCT}% from now-price"]
        if len(ranked) > 1:
            L.append("Next: " + ", ".join(f"{r['symbol']} {r['score']}" for r in ranked[1:4]))
    else:
        top = sorted([r for r in rows if r.get("eligible", True)], key=lambda r: r["score"], reverse=True)[:3]
        L.append("NO TRADE - nothing passed all gates with a good score.")
        L += [f"  {r['symbol']} ({r['score']}): {r['fails'] or 'score below minimum'}" for r in top]
        rel = [r for r in top if r.get("relaxed_passed") and not r["passed"]]
        if rel:
            L.append("Watch only (rejected ONLY by gap / volume-climax guards): " + ", ".join(f"{r['symbol']} {r['score']}" for r in rel))
    own = sorted([r for r in rows if not r.get("eligible", True) and r["passed"]], key=lambda r: r["score"], reverse=True)[:2]
    if own:
        L.append("Own-scan only (not on Chartink, not pick-eligible): " + ", ".join(f"{r['symbol']} {r['score']}" for r in own))
    return "\n".join(L)


def track(up, d, watch, sym2key, avg, best, eq, sector_map):
    """Per-minute order-book tape until TRACK_UNTIL. Safe to restart: alert state is kept in fired.json, snapshots by file."""
    if past(TRACK_UNTIL) and not os.getenv("RADAR_SIM"):
        return
    fpath = d / "fired.json"
    fired = set(json.load(open(fpath))) if fpath.exists() else set()
    last_vol = {}
    entry = best.get("now_ltp") if best else None
    while True:
        q = up.quotes([sym2key[s] for s in watch])
        rows, ts = [], now_ist().strftime("%H:%M:%S")
        for s in watch:
            r = q.get(sym2key[s])
            if not r:
                continue
            dv = r["volume"] - last_vol.get(s, r["volume"])
            last_vol[s] = r["volume"]
            base = avg.get(s, 0) / 375 if avg.get(s) else np.nan
            rows.append(dict(ts=ts, symbol=s, ltp=r["ltp"], chg_pct=r["chg_pct"], volume=r["volume"], vol_delta_1m=dv,
                             vol_delta_x_avgmin=round(dv / base, 1) if base == base and base else np.nan, atp=r["atp"], ltp_vs_atp_pct=r["ltp_vs_atp_pct"],
                             buy_qty=r["buy_qty"], sell_qty=r["sell_qty"], ba_ratio=r["ba_ratio"], b1p=r["b1p"], b1q=r["b1q"],
                             a1p=r["a1p"], a1q=r["a1q"], bid5_qty=r["bid5_qty"], ask5_qty=r["ask5_qty"],
                             bid5_orders=r["bid5_orders"], ask5_orders=r["ask5_orders"], high=r["high"], low=r["low"], at_uc=r["at_uc"]))
            if UC_ALERTS_ENABLED and r["at_uc"] and r["band_pct"] >= UC_ALERT_MIN_BAND and f"uc:{s}" not in fired:
                fired.add(f"uc:{s}"); tg(f"UC LOCKED: {s} at {r['ltp']} ({r['chg_pct']}%) {ts}")
            if best and s == best["symbol"] and entry:
                mv = (r["ltp"] / entry - 1) * 100
                if mv >= TARGET_PCT and "target" not in fired:
                    fired.add("target"); tg(f"PICK {s}: +{mv:.1f}% from alert price ({r['ltp']})")
                if mv <= STOP_PCT and "stop" not in fired:
                    fired.add("stop"); tg(f"PICK {s}: {mv:.1f}% - stop level touched ({r['ltp']})")
        append_csv(d / "watch_ticks.csv", rows)
        json.dump(sorted(fired), open(fpath, "w"))
        for t in SNAP_TIMES[3:]:
            lab = t[:5].replace(":", "")
            if past(t) and not (d / f"universe_{lab}.csv.gz").exists():
                sn = universe.snapshot(up, eq, lab)
                save_csv(sn, d / f"universe_{lab}.csv.gz")
                append_csv(d / "breadth.csv", [universe.breadth(sn, lab)])
                save_csv(universe.sector_stats(sn, sector_map), d / f"sectors_{lab}.csv")
        if os.getenv("RADAR_SIM") == "1" or past(TRACK_UNTIL):
            break
        _t.sleep(TICK_EVERY)


def run_eod(up=None):
    up = up or Upstox(os.getenv("UPSTOX_ACCESS_TOKEN", "").strip())
    date, d = today_str(), day_dir()
    if (d / "eod_done.txt").exists() and os.getenv("RADAR_FORCE") != "1":
        log("EOD already completed today"); return
    if not up.check():
        tg("RADAR EOD: Upstox token invalid - cannot compute outcomes (the watchdog retries automatically)."); sys.exit(1)
    try:
        _eod(up, d, date)
        _mark(d, "eod_done.txt")
    finally:
        git_sync(f"{date} EOD save")


def _eod(up, d, date):
    eq_all, eq, _ = universe.split_instruments(up.instruments())
    sym2key = dict(zip(eq_all.symbol, eq_all.key))
    sn = universe.snapshot(up, eq, "eod")
    if sn.empty or (sn["volume"] > 0).sum() < 100:
        if market_open_today(up):
            raise RuntimeError("EOD snapshot came back empty while the market was open - will be retried")
        tg(f"RADAR EOD {date}: market looked closed / no data."); return
    save_csv(sn, d / "universe_eod.csv.gz")
    b = universe.breadth(sn, "eod"); append_csv(d / "breadth.csv", [b])
    sn["hi_vs_prev"] = ((sn["high"] / sn["prev_close"] - 1) * 100).round(2)
    cl = json.load(open(d / "chartink_list.json")) if (d / "chartink_list.json").exists() else {"valid": []}
    if not cl["valid"] and os.getenv("CHARTINK_URL"):          # row came after our deadline: fetch it now for the record
        try:
            late = chartink.fetch_925()
            if late["label"]:
                ls, ld = chartink.extract_symbols(late["bucket"])
                lv = [x for x in ls if x in sym2key]
                cl = dict(label=late["label"], found_at="EOD", valid=lv, parsed=ls, unmatched=[x for x in ls if x not in sym2key],
                          dropped_tokens=ld, meta=chartink.extract_meta(late["bucket"], lv))
                json.dump(cl, open(d / "chartink_list.json", "w"), indent=1)
                json.dump(late["bucket"], open(d / "chartink_raw_bucket.json", "w"))
        except Exception as e:
            log(f"late chartink fetch failed: {e}")
    listed = set(cl["valid"])
    big = sn[(sn["hi_vs_prev"] >= 15) & (sn["volume"] > 0)].copy()
    big["in_chartink"] = big["symbol"].isin(listed)
    save_csv(big[["symbol", "prev_close", "high", "ltp", "hi_vs_prev", "chg_pct", "at_uc", "band_pct", "turnover_cr", "in_chartink"]], d / "market_movers_15pct.csv")
    L = [f"RADAR EOD {date}",
         f"Market: {b['traded']} traded of {b['instruments']}; UC {b['at_uc']}; high>=15%: {len(big)} stocks; Chartink list had {len(listed)} names",
         f"Scanner recall: {int(big['in_chartink'].sum())}/{len(big)} of the >=15% movers were on your 9:25 list"]
    miss = big[~big["in_chartink"]].sort_values("hi_vs_prev", ascending=False).head(6)
    if len(miss):
        L.append("Missed by list: " + ", ".join(f"{r.symbol} +{r.hi_vs_prev}%" for r in miss.itertuples()))
    fp = d / "features_0925.csv"
    if fp.exists():
        feat = pd.read_csv(fp)
        ref_ts = at(REF_TIME)
        (d / "candles").mkdir(exist_ok=True)
        out, snap = [], sn.set_index("symbol")
        for r in feat.itertuples():
            try:
                mc = up.intraday_candles(sym2key[r.symbol])
                if mc.empty:
                    mc = up.hist_candles(sym2key[r.symbol], "1minute", today_str(), today_str())
                save_csv(mc, d / "candles" / f"{r.symbol}_1m.csv")
                uc = float(snap.loc[r.symbol, "uc"]) if r.symbol in snap.index else 0
                o = review.candle_outcome(mc, ref_ts, r.ref_px, r.prev_close, uc)
            except Exception:
                o = {}
            out.append({"symbol": r.symbol, **o})
        oc = pd.DataFrame(out)
        full = feat.merge(oc, on="symbol", how="left")
        full["y15"] = (full["hi_vs_prev"] >= 15).astype(int)
        full["y_uc"] = full["hit_uc"].fillna(False).astype(int)
        full["y10_tradable"] = (full["hi_vs_ref"] >= 10).astype(int)
        save_csv(full, d / "outcomes.csv")
        mp = "data/master_features.csv"
        old = pd.read_csv(mp) if os.path.exists(mp) else pd.DataFrame()
        m = pd.concat([old[old["date"] != date] if len(old) else old, full], ignore_index=True)
        m.to_csv(mp, index=False)
        winners = full[full["y15"] == 1].sort_values("hi_vs_prev", ascending=False)
        ck = full[full["source"].isin(["chartink", "both"])]
        ex = full[full["source"] == "replica"]
        L.append(f"Chartink names: {len(ck)} tracked, {int(ck['y15'].sum())} reached +15% from prev close, {int(ck['y_uc'].sum())} hit UC | own-scan extras: {len(ex)} tracked, {int(ex['y15'].sum())} reached +15%")
        for r in winners.itertuples():
            L.append(f"  {r.symbol}: high +{r.hi_vs_prev}% (from 9:25: +{r.hi_vs_ref}% at {r.time_of_high}) | gates: {'PASSED' if r.passed else r.fails} | score {r.score}")
        pk = json.load(open(d / "pick.json")) if (d / "pick.json").exists() else {}
        if pk.get("pick"):
            x = full[full["symbol"] == pk["pick"]].iloc[0]
            L.append(f"Our pick {pk['pick']}: from 9:25 high {x['hi_vs_ref']:+}% close {x['close_vs_ref']:+}% (dip before high {x['max_dip_before_high']}%)")
        else:
            L.append("Our pick: NO TRADE today")
        el = full[full["eligible"].fillna(True).astype(bool)] if "eligible" in full.columns else full
        if "relaxed_passed" in el.columns:
            st, rx = el[el["passed"] == True], el[(el["relaxed_passed"] == True) & (el["passed"] != True)]
            L.append(f"Gate test: strict passed {len(st)} (+15%: {int(st['y15'].sum())}) | rejected only by gap/volume guards {len(rx)} (+15%: {int(rx['y15'].sum())})")
        txt, tab = review.lift(m)
        L.append(txt)
        if tab is not None:
            save_csv(tab, d / "feature_lift.csv")
    tg("\n".join(L))
    tg_doc(d / "outcomes.csv", f"outcomes {date}")
    tg_doc(d / "market_movers_15pct.csv", f"market-wide >=15% movers {date}")


def run_check(up=None):
    up = up or Upstox(os.getenv("UPSTOX_ACCESS_TOKEN", "").strip())
    L, ok = [], lambda b: "OK  " if b else "FAIL"
    t_now = now_ist(); L.append(f"time {t_now.strftime('%a %H:%M')} IST ({'market hours' if t_now.weekday() < 5 and '09:15' <= t_now.strftime('%H:%M') <= '15:30' else 'OUTSIDE market hours - live depth/candle checks are inconclusive'})")
    try:
        L.append(f"{ok(up.check())} Upstox token / quotes")
        raw_inst = up.instruments()
        eq_all, eq, idx = universe.split_instruments(raw_inst)
        types = raw_inst[raw_inst['segment'] == 'NSE_EQ']['instrument_type'].value_counts().head(6).to_dict() if 'instrument_type' in raw_inst else {}
        L.append(f"{ok(len(eq) > 1500)} universe: {len(eq)} equities used (of {len(eq_all)} NSE_EQ), {len(idx)} indices; types {types}")
        q = up.quotes(eq["key"].head(40).tolist())
        liquid = sorted(q.items(), key=lambda kv: -kv[1]["volume"])[:3]
        for k, v in liquid:
            L.append(f"   {k}: ltp {v['ltp']} prev {v['prev_close']} ohlc.close {v['ohlc_close']} band {v['band_pct']}% (raw {v['band_raw_pct']}) atp {v['atp']} buy/sell {v['buy_qty']}/{v['sell_qty']} depth b1 {v['b1q']} a1 {v['a1q']}")
        k0 = liquid[0][0] if liquid else eq["key"].iloc[0]
        mc = up.intraday_candles(k0)
        inside = t_now.weekday() < 5 and "09:20" <= t_now.strftime("%H:%M") <= "15:30"
        L.append(("OK   " if len(mc) else ("FAIL " if inside else "n/a  ")) + f"intraday 1-min candles today: {len(mc)} rows" + ("" if len(mc) or inside else " (expected: market not open yet - re-run during market hours)"))
        to = (now_ist().date() - timedelta(days=1)).strftime("%Y-%m-%d"); frm1 = (now_ist().date() - timedelta(days=6)).strftime("%Y-%m-%d")
        hm = up.hist_candles(k0, "1minute", frm1, to)
        L.append(f"{ok(len(hm) > 300)} historical 1-min candles (last sessions): {len(hm)} rows, last {hm['ts'].iloc[-1] if len(hm) else '-'}")
        frm = (now_ist().date() - timedelta(days=400)).strftime("%Y-%m-%d")
        dc = up.day_candles(k0, frm, to)
        L.append(f"{ok(len(dc) > 200)} daily candles for the 400-day production request: {len(dc)} rows")
    except Exception as e:
        L.append(f"FAIL Upstox: {e}")
    try:
        sm = universe.load_sector_map(); L.append(f"{ok(len(sm) > 100)} sector map: {len(sm)} symbols (rest filled from NSE quote)")
    except Exception as e:
        L.append(f"FAIL sector map: {e}")
    try:
        bh = universe.load_bhav(2); L.append(f"{ok(len(bh) > 100)} NSE bhavcopy delivery data: {len(bh)} symbols")
    except Exception as e:
        L.append(f"FAIL bhavcopy: {e}")
    try:
        s, r, st = events.gather_all(["HPL"], {"HPL": "HPL Electric"})
        nq = r["HPL"].get("nse_quote") or {}
        L.append(f"news {ok(st['news_ok'] == 1)} NSE filings {ok(st['nse_ok'] == 1)} NSE quote {ok(st['nsq_ok'] == 1)}{(' [' + st['nsq_err'][0] + ']') if st['nsq_err'] else ''} -> band {nq.get('price_band_nse')}, sector {nq.get('nse_sector')}, issued {nq.get('issued_size')}, surveillance '{nq.get('surveillance')}', pre-open IEP {nq.get('preopen_iep')}")
    except Exception as e:
        L.append(f"FAIL events: {e}")
    try:
        res = chartink.fetch_925()
        labs = res["diag"]["labels_seen"]
        L.append(f"Chartink backtest: payloads {res['diag']['n_payloads']}, latest rows {labs[-3:]}, today's 9:25 row: {'FOUND' if res['label'] else 'not there yet'}")
        if labs:
            L.append("   candle labels are START-time (9:25 row = 9:25-9:30 candle)" if labs[-1].endswith("15:25") else f"   last label {labs[-1]}: label convention unclear")
        if res["label"]:
            syms, drop = chartink.extract_symbols(res["bucket"]); L.append(f"   parsed {len(syms)} symbols, dropped tokens {drop[:8]}")
    except Exception as e:
        L.append(f"FAIL Chartink: {e}")
    tg("RADAR self-test\n" + "\n".join(L))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["morning", "eod", "check", "save"], default="morning")
    a = ap.parse_args()
    if a.mode == "save":                      # final always() step: never lose recorded data if a job is cancelled / times out
        git_sync(f"{today_str()} final save")
    else:
        {"morning": run_morning, "eod": run_eod, "check": run_check}[a.mode]()
