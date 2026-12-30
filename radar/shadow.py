"""Shadow tests for every BUY alert of the day (uc-radar pick + live/sweep BUYs, S1, S1 no-BA, S2).
Nothing is traded or sent: at EOD each alert is replayed on its 1-minute candles under several entry rules,
and the results go to records/alert_shadow.csv for analysis.

Entry rules
  now          buy at the alert price (what the alert says today)
  dip_1/1.5/2  limit order 1 / 1.5 / 2 % below the alert price, valid DIP_WINDOW_MIN minutes; unfilled = no trade
  confirm      wait CONFIRM_WAIT_MIN minutes, then buy only if the stock breaks above the high it had at the alert
               (within CONFIRM_WINDOW_MIN minutes), at that high + SLIP_PCT; otherwise no trade
Exit (same for all): +TARGET_PCT target or STOP_PCT stop from the entry price, else the last candle (close).
If target and stop fall inside the same minute, the stop is assumed first (worst case)."""
import pandas as pd

TARGET_PCT, STOP_PCT = 5.0, -2.5
DIP_WINDOW_MIN = 20
CONFIRM_WAIT_MIN, CONFIRM_WINDOW_MIN = 3, 30
SLIP_PCT = 0.1
COST_PCT = 0.10          # round-trip charges guess, taken off every filled trade
DIPS = (1.0, 1.5, 2.0)


def _hm(ts):
    return str(ts)[11:16]


def _plus(hm, minutes):
    h, m = map(int, hm.split(":"))
    t = h * 60 + m + minutes
    return f"{t // 60:02d}:{t % 60:02d}"


def _exit(path, entry):
    """path = candles after the entry minute. -> (pnl_pct, reason, time, close_pnl_pct)"""
    if path.empty:
        return None, "no data", "", None
    close_pnl = round((path["close"].iloc[-1] / entry - 1) * 100 - COST_PCT, 2)
    for r in path.itertuples():
        if (r.low / entry - 1) * 100 <= STOP_PCT:
            return round(STOP_PCT - COST_PCT, 2), "stop", r.hm, close_pnl
        if (r.high / entry - 1) * 100 >= TARGET_PCT:
            return round(TARGET_PCT - COST_PCT, 2), "target", r.hm, close_pnl
    return close_pnl, "close", path["hm"].iloc[-1], close_pnl


def replay(c, alert_hms, alert_price):
    """c = 1-min candles (ts, open, high, low, close, volume); alert_hms = 'HH:MM:SS'. -> list of result dicts"""
    c = c.copy()
    c["hm"] = c["ts"].map(_hm)
    a_hm = str(alert_hms)[:5]
    before = c[c.hm <= a_hm]
    after = c[c.hm > a_hm]
    out = []

    pnl, why, t, cp = _exit(after, alert_price)
    out.append(dict(variant="now", filled=True, fill_time=str(alert_hms)[:8], entry=alert_price,
                    pnl_pct=pnl, exit_reason=why, exit_time=t, close_pnl_pct=cp))

    win = after[after.hm <= _plus(a_hm, DIP_WINDOW_MIN)]
    for d in DIPS:
        lim = round(alert_price * (1 - d / 100), 2)
        hit = win[win.low <= lim]
        if hit.empty:
            out.append(dict(variant=f"dip_{d:g}", filled=False, entry=lim, exit_reason="not filled"))
            continue
        f_hm = hit["hm"].iloc[0]
        pnl, why, t, cp = _exit(after[after.hm > f_hm], lim)
        out.append(dict(variant=f"dip_{d:g}", filled=True, fill_time=f_hm, entry=lim,
                        pnl_pct=pnl, exit_reason=why, exit_time=t, close_pnl_pct=cp))

    level = float(before["high"].max()) if len(before) else alert_price
    cw = after[(after.hm >= _plus(a_hm, CONFIRM_WAIT_MIN)) & (after.hm <= _plus(a_hm, CONFIRM_WINDOW_MIN))]
    brk = cw[cw.high > level]
    if brk.empty:
        out.append(dict(variant="confirm", filled=False, entry=round(level * (1 + SLIP_PCT / 100), 2), exit_reason="no breakout"))
    else:
        f_hm = brk["hm"].iloc[0]
        e = round(level * (1 + SLIP_PCT / 100), 2)
        pnl, why, t, cp = _exit(after[after.hm > f_hm], e)
        out.append(dict(variant="confirm", filled=True, fill_time=f_hm, entry=e,
                        pnl_pct=pnl, exit_reason=why, exit_time=t, close_pnl_pct=cp))

    # how deep and how fast the stock dipped right after the alert (the pattern being studied)
    first15 = after[after.hm <= _plus(a_hm, 15)]
    dip15 = round((first15["low"].min() / alert_price - 1) * 100, 2) if len(first15) else None
    up15 = round((first15["high"].max() / alert_price - 1) * 100, 2) if len(first15) else None
    for r in out:
        r.update(alert_vs_day_high_pct=round((alert_price / level - 1) * 100, 2), low_15min_pct=dip15, high_15min_pct=up15)
    return out


def todays_alerts(d, date, records_dir="records"):
    """-> DataFrame(date, time, source, symbol, alert_price) for every alert logged today, from all strategies."""
    import os, json
    rows = []
    ap = d / "alerts.csv"
    if ap.exists():
        al = pd.read_csv(ap)
        for b in al[al["kind"] == "BUY"].to_dict("records"):
            px = b.get("price")
            rows.append(dict(time=b["ts"], source=f"radar {b.get('source', 'live')}", symbol=b["text"].split()[1],
                             alert_price=float(px) if pd.notna(px) else None))
    pk = d / "pick.json"
    if pk.exists():
        j = json.load(open(pk))
        if j.get("pick"):
            rows.append(dict(time="09:30:30", source="radar pick", symbol=j["pick"], alert_price=float(j.get("now_px") or j.get("ref_px"))))
    for f, name in (("chartink_925_alerts_log.csv", None), ("s2_alerts_log.csv", "S2")):
        p = os.path.join(records_dir, f)
        if os.path.exists(p):
            a = pd.read_csv(p)
            for r in a[a["date"] == date].to_dict("records"):
                src = name or ("S1 no-BA" if str(r.get("strategy")) == "S1_NO_BIDASK" else "S1")
                rows.append(dict(time=str(r["time_ist"])[:8], source=src, symbol=r["symbol"], alert_price=float(r["alert_price"])))
    df = pd.DataFrame(rows, columns=["time", "source", "symbol", "alert_price"])
    df.insert(0, "date", date)
    return df
