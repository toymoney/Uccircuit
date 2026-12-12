"""Hard gates + transparent soft score. Weights are priors, NOT fitted - the EOD review tells you
which ones actually separate movers once enough days are recorded."""
import numpy as np
from .config import GATES as G, MIN_SCORE, W


def _n(x, d=0.0):
    return d if x is None or (isinstance(x, float) and np.isnan(x)) else x


def evaluate(f):
    fails = []
    px = _n(f.get("ref_px"))
    if px < G["min_price"]: fails.append(f"price<{G['min_price']}")
    band = _n(f.get("band_pct"))
    if band and band < G["min_band_pct"]: fails.append(f"band {band}%<20 (cannot reach +15-20%)")
    g = _n(f.get("gain_925"))
    if g < G["min_gain"]: fails.append(f"gain {g}%<{G['min_gain']}")
    if g > G["max_gain"]: fails.append(f"gain {g}%>{G['max_gain']} extended")
    if _n(f.get("gap_pct")) > G["max_gap"]: fails.append(f"gap {f.get('gap_pct')}%>{G['max_gap']} blow-off risk")
    if _n(f.get("vol_ratio_925")) > G["max_vol_ratio"]: fails.append(f"vol {f.get('vol_ratio_925')}x climax")
    if _n(f.get("turnover_cr")) < G["min_turnover_cr"]: fails.append("too illiquid")
    if f.get("room_to_uc_925") is not None and band and _n(f.get("room_to_uc_925")) < G["min_room_to_uc"]:
        fails.append("little room to UC")
    if f.get("has_quote") and _n(f.get("ltp_vs_atp_pct")) < G["min_ltp_vs_atp"]: fails.append("below ATP")
    if _n(f.get("since_ref_pct")) > G["max_chase_since_ref"]: fails.append(f"already +{f.get('since_ref_pct')}% since 9:25")
    if _n(f.get("catalyst_score")) <= -2: fails.append("negative news")

    s = {}
    s["vol"] = W["vol"] * min(_n(f.get("vol_ratio_925")), 2.0) / 2.0
    s["spike"] = W["spike"] * min(_n(f.get("max_1m_ratio")), 40.0) / 40.0
    s["clv"] = W["clv"] * max(0.0, _n(f.get("clv_925"), 0.0) - 0.7) / 0.3
    s["atp"] = W["atp"] * min(max(_n(f.get("ltp_vs_atp_pct")), 0), 3.0) / 3.0
    s["bidask"] = W["bidask"] * min(_n(f.get("ba_ratio_925")), 3.0) / 3.0 if f.get("has_quote") else 0.0
    s["base"] = (8 if _n(f.get("ret_5d"), 99) <= 8 else 0) + (4 if _n(f.get("ret_20d"), 99) <= 15 else 0)
    d52 = _n(f.get("dist_52w_high_pct"), 99)
    s["breakout"] = (8 if f.get("brk_20d") else 0) + (4 if d52 <= 10 else 0)
    s["vdu"] = W["vdu"] if _n(f.get("vdu_ratio"), 9) < 0.8 else 0
    s["contraction"] = W["contraction"] if _n(f.get("contraction"), 9) < 0.8 else 0
    s["sector"] = (4 if _n(f.get("sector_median_chg")) >= 1.0 else 0) + (2 if _n(f.get("sector_rank"), 99) <= 3 else 0)
    s["catalyst"] = W["catalyst"] * min(max(_n(f.get("catalyst_score")), 0), 3) / 3.0
    s["delivery"] = W["delivery"] if _n(f.get("deliv_prev")) >= 50 else 0
    s["accel"] = W["accel"] if _n(f.get("accel")) >= 0.5 else 0
    score = round(sum(s.values()), 1)
    soft = [x for x in fails if x.startswith(("gap ", "vol "))]       # blow-off guards that rest on a single example
    return dict(passed=not fails, relaxed_passed=len(soft) == len(fails), fails="; ".join(fails), score=score,
                parts={k: round(v, 1) for k, v in s.items()})


def pick(rows):
    """rows: list of dict with evaluate() output merged. Returns (best or None, ranked list)."""
    ok = sorted([r for r in rows if r["passed"]], key=lambda r: r["score"], reverse=True)
    best = ok[0] if ok and ok[0]["score"] >= MIN_SCORE else None
    return best, ok
