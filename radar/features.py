"""Per-stock feature extraction: technicals (daily), opening-minutes tape (1-min), order book."""
import numpy as np
import pandas as pd


def daily_features(dc, ref_px):
    if dc is None or len(dc) < 25:
        return {}
    dc = dc.sort_values("ts").reset_index(drop=True)
    c, h, l, v = dc["close"], dc["high"], dc["low"], dc["volume"]
    last = float(c.iloc[-1])
    avg20 = float(v.iloc[-20:].mean())
    chg = c.pct_change() * 100
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr5, atr20 = float(tr.iloc[-5:].mean()), float(tr.iloc[-20:].mean())
    ret = lambda n: (last / float(c.iloc[-1 - n]) - 1) * 100 if len(c) > n else np.nan
    hi52, hi20 = float(h.iloc[-250:].max()), float(h.iloc[-20:].max())
    return dict(
        avg_vol_20d=avg20, avg_turnover_cr=round(avg20 * last / 1e7, 2), ret_1d=round(ret(1), 2), ret_5d=round(ret(5), 2),
        ret_20d=round(ret(20), 2), dist_52w_high_pct=round((hi52 / ref_px - 1) * 100, 2) if ref_px else np.nan,
        high_20d=hi20, brk_20d=bool(ref_px and ref_px > hi20), atr20_pct=round(atr20 / last * 100, 2),
        contraction=round(atr5 / atr20, 2) if atr20 > 0 else np.nan,
        vdu_ratio=round(float(v.iloc[-3:].mean()) / avg20, 2) if avg20 > 0 else np.nan,
        above_50dma=bool(last > c.iloc[-50:].mean()) if len(c) >= 50 else None,
        above_200dma=bool(last > c.iloc[-200:].mean()) if len(c) >= 200 else None,
        big_moves_60d=int((chg.iloc[-60:].abs() >= 9.5).sum()), up_days_5=int((chg.iloc[-5:] > 0).sum()))


def intraday_features(mc, ref_ts, avg_vol_20d):
    """Opening tape up to ref_ts (09:15 -> 09:25): volume surge, one-minute spikes, VWAP, acceleration."""
    if mc is None or mc.empty:
        return {}
    w = mc[mc["ts"] < ref_ts].reset_index(drop=True)
    if w.empty:
        return {}
    v = w["volume"].astype(float)
    tot = float(v.sum())
    base = avg_vol_20d / 375.0 if avg_vol_20d else np.nan
    tp = (w["high"] + w["low"] + w["close"]) / 3
    vwap = float((tp * v).sum() / tot) if tot > 0 else np.nan
    ref_px, hi, lo = float(w["close"].iloc[-1]), float(w["high"].max()), float(w["low"].min())
    med = float(v.median())
    return dict(
        ref_px=ref_px, open_d=float(w["open"].iloc[0]), vol_first10=int(tot),
        vol_ratio_925=round(tot / avg_vol_20d, 3) if avg_vol_20d else np.nan,
        max_1m_vol=int(v.max()), max_1m_ratio=round(float(v.max()) / base, 1) if base else np.nan,
        spike_minute=w["ts"].iloc[int(v.idxmax())].strftime("%H:%M"),
        n_spike_min=int((v > 5 * base).sum()) if base else 0,
        spike_vs_median=round(float(v.max()) / med, 1) if med > 0 else np.nan,
        vwap_925=round(vwap, 2), ref_vs_vwap_pct=round((ref_px / vwap - 1) * 100, 2) if vwap and vwap > 0 else np.nan,
        green_share=round(float((w["close"] > w["open"]).mean()), 2), hi_925=hi, lo_925=lo,
        clv_925=round((ref_px - lo) / (hi - lo), 2) if hi > lo else 1.0,
        accel=round(float(v.iloc[-3:].sum()) / tot, 2) if tot > 0 else np.nan)
