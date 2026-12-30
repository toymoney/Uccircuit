"""Modes: morning (record + pick), eod (outcomes + review), check (connectivity self-test)."""
import argparse, json, os, sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import numpy as np
import pandas as pd
from . import events, universe, features, scoring, review, alerts, scan, shadow
from .config import *
from .upstox import Upstox, TokenError
from .util import now_ist, today_str, at, past, wait_until, day_dir, log, tg, tg_doc, git_sync
import time as _t

_T0 = _t.time()


class HandOff(Exception):
    """Raised when a fresh job has been started to continue tracking (GitHub's 6-hour job limit)."""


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
    # No watchdog any more: a late or backup scheduled start runs like a manual one and resumes from the saved files.
    # The workflow's concurrency group makes sure two morning runs never overlap.
    if not mk.exists():
        mk.write_text(now_ist().isoformat())
        git_sync(f"{date} morning started")
    try:
        _morning(up, d, date)
        _mark(d, "morning_done.txt")
    except HandOff:
        log("job time limit near - tracking continues in a fresh job")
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
    git_sync(f"{date} market snapshots")
    wp, fp, pp = d / "watch.json", d / "features_0925.csv", d / "pick.json"
    if wp.exists():                               # resumed (restart / handoff): today's list was already made
        watch = json.load(open(wp))
        pk = json.load(open(pp)) if pp.exists() else {}
        best = dict(symbol=pk["pick"], now_ltp=pk.get("now_px")) if pk.get("pick") else None
        feat = pd.read_csv(fp) if fp.exists() else pd.DataFrame()
        avg = dict(zip(feat["symbol"], feat["avg_vol_20d"].fillna(0))) if "avg_vol_20d" in feat else {}
        log(f"resuming: today's list of {len(watch)} stocks already made")
    else:
        on_time = len(snaps) == 3 and late_max <= LATE_SNAP_TOLERANCE
        rep_syms = scan.run(up, eq, sym2key, snaps, bhav, on_time)
        save_csv(pd.DataFrame({"symbol": rep_syms}), d / "scan_0925.csv")
        watch, candles, best = _list_and_features(up, d, date, sym2key, sym2name, s1_by_sym, sec1, sector_map, bhav, rep_syms, late_max, b)
        avg = {s: (features.daily_features(candles[s][0], None).get("avg_vol_20d", 0) if candles[s][0] is not None else 0) for s in watch}
    track(up, d, watch, sym2key, avg, best, eq, sector_map)


def _list_and_features(up, d, date, sym2key, sym2name, s1_by_sym, sec1, sector_map, bhav, rep_syms, late_max, b):
    watch = [x for x in rep_syms if x in sym2key]
    ck_meta = {}
    log(f"own 9:25 scan: {len(watch)} stocks pass; tracking all of them")
    json.dump(watch, open(d / "watch.json", "w"))
    if not watch:
        json.dump(dict(pick=None, ref_px=None, now_px=None, ranked=[], fallback=False), open(d / "pick.json", "w"))
        if SEND_NO_TRADE:
            tg("NO TRADE")
        git_sync(f"{date} list")
        return watch, {}, None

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
        f["source"], f["eligible"] = "scan", True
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
                   now_px=best["now_ltp"] if best else None, ranked=[r["symbol"] for r in ranked[:5]], fallback=False),
              open(d / "pick.json", "w"))
    if best:
        tg(f"BUY {best['symbol']} for UC")
    elif SEND_NO_TRADE:
        tg("NO TRADE")
    git_sync(f"{date} list + features")
    return watch, candles, best


def _handoff():
    try:
        from .watchdog import dispatch
        dispatch(os.getenv("GITHUB_REPOSITORY", ""), "radar_morning.yml", os.getenv("GITHUB_REF_NAME", "main"))
        return True
    except Exception as e:
        log(f"handoff failed: {e}")
        return False


def track(up, d, watch, sym2key, avg, best, eq, sector_map):
    """Per-minute order-book tape until TRACK_UNTIL, with live alerts. Safe to restart: alert state is kept in fired.json, snapshots by file."""
    if past(TRACK_UNTIL) and not os.getenv("RADAR_SIM"):
        return
    fpath = d / "fired.json"
    fired = set(json.load(open(fpath))) if fpath.exists() else set()
    last_vol, hist = {}, {}
    entry = best.get("now_ltp") if best else None
    wl = set(watch)
    if best:
        fired.add(f"pick:{best['symbol']}")           # never repeat the 9:30 pick as a live signal
    prev_sweep, last_sweep, last_sync, errs, handoff_failed = None, 0.0, _t.time(), 0, False
    while True:
        try:
            q = up.quotes([sym2key[s] for s in watch]) if watch else {}
            rows, new_alerts = [], []
            now = now_ist()
            ts, mod = now.strftime("%H:%M:%S"), now.hour * 60 + now.minute
            live_alerts = not past(ALERT_UNTIL)
            for s in watch:
                r = q.get(sym2key[s])
                if not r:
                    continue
                dv = r["volume"] - last_vol.get(s, r["volume"])
                last_vol[s] = r["volume"]
                base = avg.get(s, 0) / 375 if avg.get(s) else np.nan
                dvx = round(dv / base, 1) if base == base and base else np.nan
                rows.append(dict(ts=ts, symbol=s, ltp=r["ltp"], chg_pct=r["chg_pct"], volume=r["volume"], vol_delta_1m=dv,
                                 vol_delta_x_avgmin=dvx, atp=r["atp"], ltp_vs_atp_pct=r["ltp_vs_atp_pct"],
                                 buy_qty=r["buy_qty"], sell_qty=r["sell_qty"], ba_ratio=r["ba_ratio"], b1p=r["b1p"], b1q=r["b1q"],
                                 a1p=r["a1p"], a1q=r["a1q"], bid5_qty=r["bid5_qty"], ask5_qty=r["ask5_qty"],
                                 bid5_orders=r["bid5_orders"], ask5_orders=r["ask5_orders"], high=r["high"], low=r["low"], at_uc=r["at_uc"]))
                if UC_ALERTS_ENABLED and r["at_uc"] and r["band_pct"] >= UC_ALERT_MIN_BAND and f"uc:{s}" not in fired:
                    fired.add(f"uc:{s}"); tg(f"UC LOCKED: {s} at {r['ltp']} ({r['chg_pct']}%) {ts}")
                if best and s == best["symbol"] and entry:
                    mv = (r["ltp"] / entry - 1) * 100
                    if (r["at_uc"] or r["chg_pct"] >= TARGET_PCT) and "target" not in fired:
                        fired.add("target"); tg(f"TARGET {s} {r['chg_pct']:+.1f}% LTP {r['ltp']}")
                    if mv <= STOP_PCT and "stop" not in fired:
                        fired.add("stop"); tg(f"STOP {s} {mv:.1f}% from buy price, LTP {r['ltp']}")
                a = alerts.tick_alerts(s, r, dvx, hist, fired, mod)
                if live_alerts:
                    new_alerts += a
            if live_alerts and _t.time() - last_sweep >= SWEEP_EVERY:      # whole-market check for NEW movers
                last_sweep = _t.time()
                try:
                    sn = universe.snapshot(up, eq, "sweep")
                    a, prev_sweep = alerts.sweep_alerts(sn, prev_sweep, wl, fired)
                    new_alerts += a
                except TokenError:
                    raise
                except Exception as e:
                    log(f"sweep failed: {e}")
            if new_alerts:
                tg("\n".join(t for _, t in new_alerts))
                append_csv(d / "alerts.csv", [{"ts": ts, "kind": k, "text": t,
                                              **(alerts.DETAILS.get(t.split()[1], {}) if k == "BUY" else {})} for k, t in new_alerts])
            append_csv(d / "watch_ticks.csv", rows)
            json.dump(sorted(fired), open(fpath, "w"))
            for t in SNAP_TIMES[3:]:
                lab = t[:5].replace(":", "")
                if past(t) and not (d / f"universe_{lab}.csv.gz").exists():
                    sn = universe.snapshot(up, eq, lab)
                    save_csv(sn, d / f"universe_{lab}.csv.gz")
                    append_csv(d / "breadth.csv", [universe.breadth(sn, lab)])
                    save_csv(universe.sector_stats(sn, sector_map), d / f"sectors_{lab}.csv")
            if _t.time() - last_sync >= GIT_SYNC_EVERY:
                last_sync = _t.time(); git_sync(f"{today_str()} tracking checkpoint {ts[:5]}")
            errs = 0
        except TokenError:
            raise
        except Exception as e:
            errs += 1
            log(f"track tick failed ({errs}/10): {e}")
            if errs >= 10:
                raise
        if os.getenv("RADAR_SIM") == "1" or past(TRACK_UNTIL):
            break
        if (not handoff_failed and os.getenv("GITHUB_ACTIONS", "").lower() == "true"
                and _t.time() - _T0 > HANDOFF_AFTER_MIN * 60):
            if _handoff():
                raise HandOff()
            handoff_failed = True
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
    fp = d / "features_0925.csv"
    listed = set(pd.read_csv(fp)["symbol"]) if fp.exists() else (set(json.load(open(d / "watch.json"))) if (d / "watch.json").exists() else set())
    big = sn[(sn["hi_vs_prev"] >= 15) & (sn["volume"] > 0)].copy()
    big["in_scan"] = big["symbol"].isin(listed)
    save_csv(big[["symbol", "prev_close", "high", "ltp", "hi_vs_prev", "chg_pct", "at_uc", "band_pct", "turnover_cr", "in_scan"]], d / "market_movers_15pct.csv")
    # 1-min candles of every 15%+ mover and every stock a BUY was sent for: shows exactly when each one took off
    ap = d / "alerts.csv"
    al = pd.read_csv(ap) if ap.exists() else pd.DataFrame()
    buys = al[al["kind"] == "BUY"] if len(al) else al
    alerted = [t.split()[1] for t in buys["text"]] if len(buys) else []
    every_alert = shadow.todays_alerts(d, date)            # radar pick + BUYs, S1, S1 no-BA, S2
    (d / "candles").mkdir(exist_ok=True)
    for sym in sorted(set(big["symbol"]) | set(alerted) | set(every_alert["symbol"])):
        if sym not in sym2key or (d / "candles" / f"{sym}_1m.csv").exists():
            continue
        try:
            mc = up.intraday_candles(sym2key[sym])
            if mc.empty:
                mc = up.hist_candles(sym2key[sym], "1minute", today_str(), today_str())
            save_csv(mc, d / "candles" / f"{sym}_1m.csv")
        except Exception as e:
            log(f"candles {sym}: {e}")
    # how every BUY did from the moment it was sent
    if len(buys):
        snap_i = sn.set_index("symbol")
        rows = []
        for b in buys.to_dict("records"):
            sym = b["text"].split()[1]
            px = float(b.get("price") or 0) if str(b.get("price", "")) not in ("", "nan") else 0.0
            if sym not in snap_i.index:
                continue
            q = snap_i.loc[sym]
            hi, cl, uc = float(q["high"]), float(q["ltp"]), float(q["uc"] or 0)
            row = {"date": date, "time": b["ts"], "symbol": sym, "source": b.get("source", ""), "alert_price": px or "",
                   "day_high": hi, "day_close": cl, "hit_uc": bool(uc and hi >= uc * 0.998)}
            cp = d / "candles" / f"{sym}_1m.csv"
            if px and cp.exists():          # best and worst move AFTER the alert minute, not the whole day
                c = pd.read_csv(cp)
                tcol = next((x for x in ("ts", "time", "timestamp") if x in c.columns), None)
                if tcol is not None:
                    after = c[c[tcol].astype(str).str[11:19] >= str(b["ts"])[:8]] if c[tcol].astype(str).str.len().max() > 10 else c
                    if len(after):
                        row["max_gain_after_alert_pct"] = round((after["high"].max() / px - 1) * 100, 2)
                        row["max_drop_after_alert_pct"] = round((after["low"].min() / px - 1) * 100, 2)
            if px:
                row["close_vs_alert_pct"] = round((cl / px - 1) * 100, 2)
            rows.append(row)
        save_csv(pd.DataFrame(rows), d / "alert_outcomes.csv")
    # shadow tests: buy now vs dip-buy limits vs wait-for-breakout, for every alert of every strategy (files only)
    srows = []
    for a in every_alert.to_dict("records"):
        cp = d / "candles" / f"{a['symbol']}_1m.csv"
        if not cp.exists():
            continue
        try:
            c = pd.read_csv(cp)
            px = a["alert_price"]
            if not px or px != px:                         # old alerts without a saved price: candle close at the alert minute
                prior = c[c["ts"].astype(str).str[11:16] <= str(a["time"])[:5]]
                if prior.empty:
                    continue
                px = float(prior["close"].iloc[-1])
            for r in shadow.replay(c, a["time"], float(px)):
                srows.append({**a, "alert_price": px, **r})
        except Exception as e:
            log(f"shadow {a['symbol']}: {e}")
    if srows:
        save_csv(pd.DataFrame(srows), d / "alert_shadow.csv")
        sp = "data/alert_shadow.csv"
        old_s = pd.read_csv(sp) if os.path.exists(sp) else pd.DataFrame()
        pd.concat([old_s[old_s["date"] != date] if len(old_s) else old_s, pd.DataFrame(srows)], ignore_index=True).to_csv(sp, index=False)
    if fp.exists():                                       # record how today's tracked stocks did (files only, no message)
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
        full = feat.merge(pd.DataFrame(out), on="symbol", how="left")
        full["y15"] = (full["hi_vs_prev"] >= 15).astype(int)
        full["y_uc"] = full["hit_uc"].fillna(False).astype(int)
        full["y10_tradable"] = (full["hi_vs_ref"] >= 10).astype(int)
        save_csv(full, d / "outcomes.csv")
        mp = "data/master_features.csv"
        old = pd.read_csv(mp) if os.path.exists(mp) else pd.DataFrame()
        m = pd.concat([old[old["date"] != date] if len(old) else old, full], ignore_index=True)
        m.to_csv(mp, index=False)
        _, tab = review.lift(m)
        if tab is not None:
            save_csv(tab, d / "feature_lift.csv")
    wl = scan.eod_watchlist(sn)
    save_csv(pd.DataFrame({"symbol": wl}), d / "eod_watchlist.csv")
    tg(", ".join(wl) if wl else "NONE")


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
    tg("RADAR self-test\n" + "\n".join(L))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["morning", "eod", "check", "save"], default="morning")
    a = ap.parse_args()
    if a.mode == "save":                      # final always() step: never lose recorded data if a job is cancelled / times out
        git_sync(f"{today_str()} final save")
    else:
        {"morning": run_morning, "eod": run_eod, "check": run_check}[a.mode]()
