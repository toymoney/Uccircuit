"""Honest answer to 'can ONE stock be picked from the 9:25 list?': replay history, count top-1 hits vs luck."""
import math
import numpy as np
import pandas as pd
from . import review, scoring

FEATS = review.FEATS + ["since_ref_pct", "list_n"]
COST = 0.25      # % per round trip: brokerage, taxes, slippage in thin small caps (assumption)


def wilson(k, n, z=1.96):
    if n == 0:
        return 0.0, 0.0
    p, den = k / n, 1 + z * z / n
    c, r = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (c - r) / den, (c + r) / den


def top1(df, col, label):
    hits = []
    for _, g in df.groupby("date"):
        g = g.dropna(subset=[col])
        if len(g):
            hits.append(int(g.loc[g[col].idxmax(), label]))
    return sum(hits), len(hits)


def loo_scores(df, feats, label, min_edge=0.04):
    """Score every row using weights learned ONLY from the other days (no peeking)."""
    out = pd.Series(0.0, index=df.index)
    for d in df["date"].unique():
        tr, te = df[df["date"] != d], df.index[df["date"] == d]
        sc = pd.Series(0.0, index=te)
        for f in feats:
            a = review.auc(tr.loc[tr[label] == 1, f + "__p"], tr.loc[tr[label] == 0, f + "__p"])
            if not np.isnan(a) and abs(a - 0.5) >= min_edge:
                sc += (a - 0.5) * df.loc[te, f + "__p"].fillna(0.5)
        out.loc[te] = sc
    return out


def report(df, label="win"):
    df = df.sample(frac=1, random_state=0).reset_index(drop=True)       # random order so ties are not biased
    feats = [f for f in FEATS if f in df.columns]
    for f in feats:
        df[f + "__p"] = df.groupby("date")[f].rank(pct=True)
    days = df["date"].nunique()
    per_day = df.groupby("date").agg(list_n=("symbol", "count"), winners=(label, "sum"))
    any_win = int((per_day["winners"] > 0).sum())
    random_rate = float((per_day["winners"] / per_day["list_n"]).mean())
    rows = []
    for f in feats:                                                       # single feature, sign chosen in-sample (optimistic)
        a = review.auc(df.loc[df[label] == 1, f + "__p"], df.loc[df[label] == 0, f + "__p"])
        if np.isnan(a):
            continue
        df["_s"] = df[f + "__p"] if a >= 0.5 else -df[f + "__p"]
        k, n = top1(df, "_s", label)
        rows.append(dict(feature=f, auc=round(a, 3), top1_hits=k, days=n, top1_rate=round(k / n, 3) if n else np.nan))
    ftab = pd.DataFrame(rows).sort_values("auc", key=lambda s: (s - 0.5).abs(), ascending=False) if rows else pd.DataFrame()
    df["loo"] = loo_scores(df, feats, label)
    k, n = top1(df, "loo", label)
    lo, hi = wilson(k, n)
    # the live rule: best SCORE among rows that pass the gates (days with no passer = no trade)
    ev = [scoring.evaluate(r) for r in df.to_dict("records")]
    df["rule_pass"] = [e["passed"] for e in ev]
    df["rule_score"] = [e["score"] if e["passed"] else np.nan for e in ev]
    rk, rn = top1(df, "rule_score", label)
    best = ftab.iloc[0] if len(ftab) else None
    picks = df.loc[df.groupby("date")["loo"].idxmax()]
    ev_rows = []
    for c in [c for c in df.columns if c.startswith("r_")]:
        m, se = picks[c].mean() - COST, (picks[c].std(ddof=1) / math.sqrt(len(picks)) if len(picks) > 1 else np.nan)
        ev_rows.append(dict(config=c.replace("r_", "target_").replace("_", "/", 1) if False else c, random_ev=round(df[c].mean() - COST, 2),
                            top1_ev=round(m, 2), ev_low=round(m - 1.96 * se, 2), ev_high=round(m + 1.96 * se, 2)))
    evtab = pd.DataFrame(ev_rows)
    prim = evtab[evtab["config"] == "r_5_2.5"].iloc[0] if (len(evtab) and (evtab["config"] == "r_5_2.5").any()) else None
    breakeven = (2.5 + COST) / 7.5
    better = lo > random_rate
    if len(evtab) and evtab["ev_low"].max() > 0:
        verdict = "Positive expected return in this sample for at least one target/stop setting - NOT yet trustworthy (several settings tried; confirm on days not used here)"
    elif better:
        verdict = f"Better than random, but NOT profitable: a +5%/-2.5% trade needs about {breakeven:.0%} wins after costs"
    else:
        verdict = "NO reliable edge shown yet (cannot be told apart from luck)"
    text = "\n".join([
        f"BACKFILL REPORT: {days} days, {len(df)} list stocks, success = +5% before -2.5% from the ~9:32 price",
        f"Days with at least one winner on the list: {any_win}/{days}",
        f"Random pick hit rate: {random_rate:.0%} (average share of winners in the list)",
        f"Best single feature (in-sample, optimistic): {best['feature']} AUC {best['auc']}, top-1 hit {best['top1_hits']}/{best['days']}" if best is not None else "No feature results",
        f"Combined score, leave-one-day-out (honest): top-1 hit {k}/{n} = {k / n:.0%}, 95% range {lo:.0%}-{hi:.0%}" if n else "Combined: not enough days",
        f"Current gates+score rule: picks on {rn} days, hit {rk}" + (f" ({rk / rn:.0%})" if rn else ""),
        (f"Break-even win rate for +5%/-2.5% after {COST}% costs: {breakeven:.0%}. Expected return per trade (%): random {prim['random_ev']}, honest top-1 pick {prim['top1_ev']} (range {prim['ev_low']} to {prim['ev_high']})" if prim is not None else "Expected-return grid: not available in this dataset"),
        ("Best setting: " + evtab.sort_values("top1_ev").iloc[-1]["config"] + f" -> {evtab.sort_values('top1_ev').iloc[-1]['top1_ev']}% per trade (range {evtab.sort_values('top1_ev').iloc[-1]['ev_low']} to {evtab.sort_values('top1_ev').iloc[-1]['ev_high']})") if len(evtab) else "",
        f"Verdict: {verdict}"])
    day_tab = df.sort_values("loo", ascending=False).groupby("date").head(1)[["date", "symbol", "loo", label]].sort_values("date")
    return dict(text="\n".join(x for x in text.split("\n") if x), ev=evtab, features=ftab, per_day=per_day.reset_index(), loo_picks=day_tab, scored=df)
