"""End-of-day outcomes + which recorded features actually separate big movers."""
import numpy as np
import pandas as pd


def candle_outcome(mc, ref_ts, ref_px, prev_close, uc):
    a = mc[mc["ts"] >= ref_ts]
    if a.empty or not ref_px:
        return {}
    hi = float(a["high"].max())
    t_hi = a.loc[a["high"].idxmax(), "ts"]
    out = dict(hi_vs_ref=round((hi / ref_px - 1) * 100, 2), hi_vs_prev=round((hi / prev_close - 1) * 100, 2),
               close_vs_ref=round((float(mc["close"].iloc[-1]) / ref_px - 1) * 100, 2),
               close_vs_prev=round((float(mc["close"].iloc[-1]) / prev_close - 1) * 100, 2),
               time_of_high=t_hi.strftime("%H:%M"),
               max_dip_before_high=round((float(a[a["ts"] <= t_hi]["low"].min()) / ref_px - 1) * 100, 2),
               hit_uc=bool(uc > 0 and hi >= uc - 0.01))
    for x in (5, 10, 15):
        hit = a[a["high"] >= ref_px * (1 + x / 100)]
        out[f"t_plus{x}"] = hit["ts"].iloc[0].strftime("%H:%M") if not hit.empty else ""
    return out


def auc(pos, neg):
    """P(random winner has a higher value than random non-winner); 0.5 = no information."""
    pos, neg = np.asarray(pos, float), np.asarray(neg, float)
    pos, neg = pos[~np.isnan(pos)], neg[~np.isnan(neg)]
    if len(pos) == 0 or len(neg) == 0:
        return np.nan
    allv = np.concatenate([pos, neg])
    ranks = pd.Series(allv).rank().to_numpy()
    return float((ranks[:len(pos)].sum() - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg)))


FEATS = ["gain_925", "gap_pct", "vol_ratio_925", "max_1m_ratio", "spike_vs_median", "n_spike_min", "clv_925",
         "ltp_vs_atp_pct", "ba_ratio_925", "ref_vs_vwap_pct", "accel", "green_share", "ret_5d", "ret_20d",
         "dist_52w_high_pct", "vdu_ratio", "contraction", "atr20_pct", "avg_turnover_cr", "turnover_cr",
         "band_pct", "deliv_prev", "catalyst_score", "sector_median_chg", "big_moves_60d", "room_to_uc_925"]


def lift(master, label="y15", min_pos=5):
    """Needs a few winners before it says anything. Returns (text, table)."""
    m = master.dropna(subset=[label])
    pos_n = int(m[label].sum())
    if pos_n < min_pos:
        return f"Feature lift: only {pos_n}/{min_pos} winners recorded so far - not enough to judge any feature.", None
    rows = []
    for f in FEATS:
        if f in m.columns:
            a = auc(m.loc[m[label] == 1, f], m.loc[m[label] == 0, f])
            if not np.isnan(a):
                rows.append((f, round(a, 2), round(float(m.loc[m[label] == 1, f].median()), 2),
                             round(float(m.loc[m[label] == 0, f].median()), 2)))
    t = pd.DataFrame(rows, columns=["feature", "auc", "winner_median", "others_median"])
    t["edge"] = (t["auc"] - 0.5).abs()
    t = t.sort_values("edge", ascending=False).drop(columns="edge")
    top = ", ".join(f"{r.feature} AUC {r.auc}" for r in t.head(5).itertuples())
    return f"Feature lift ({pos_n} winners / {len(m)} stocks, AUC 0.5 = useless): {top}", t


GRID = [(3, 1.5), (5, 2.5), (8, 4.0), (5, 5.0), (10, 5.0)]


def entry_outcome(mc, from_ts, entry_px, prev_close, uc, target=5.0, stop=-2.5):
    """Realistic trade test: enter at entry_px, did +target% come before -stop%? (same-candle ties count as stop first)."""
    a = mc[mc["ts"] >= from_ts].reset_index(drop=True)
    if a.empty or not entry_px or not prev_close:
        return {}
    ti = a.index[a["high"] >= entry_px * (1 + target / 100)]
    si = a.index[a["low"] <= entry_px * (1 + stop / 100)]
    t, s = (int(ti[0]) if len(ti) else None), (int(si[0]) if len(si) else None)
    hi = float(a["high"].max())
    hi_a, lo_a, end = a["high"].to_numpy(), a["low"].to_numpy(), float(a["close"].iloc[-1])
    grid = {}
    for tg_, sp_ in GRID:                              # realized % per trade: target first, stop first (ties = stop), else exit at the close
        ti_, si_ = np.flatnonzero(hi_a >= entry_px * (1 + tg_ / 100)), np.flatnonzero(lo_a <= entry_px * (1 - sp_ / 100))
        t0, s0 = (ti_[0] if len(ti_) else None), (si_[0] if len(si_) else None)
        grid[f"r_{tg_:g}_{sp_:g}"] = round(tg_ if (t0 is not None and (s0 is None or t0 < s0)) else (-sp_ if s0 is not None else (end / entry_px - 1) * 100), 3)
    return dict(**grid, y5=int(t is not None), win=int(t is not None and (s is None or t < s)), stop_first=int(s is not None and (t is None or s <= t)),
                min_to_target=int((a["ts"][t] - from_ts).total_seconds() // 60) if t is not None else np.nan,
                hi_vs_entry=round((hi / entry_px - 1) * 100, 2), hi_vs_prev=round((hi / prev_close - 1) * 100, 2),
                close_vs_entry=round((float(a["close"].iloc[-1]) / entry_px - 1) * 100, 2),
                y_uc=int(uc > 0 and hi >= uc - 0.01), y15=int(hi / prev_close - 1 >= 0.15), y10_entry=int(hi / entry_px - 1 >= 0.10))
