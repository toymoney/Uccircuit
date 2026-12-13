"""Whole-market view: instrument list, breadth, sector flows, previous-day delivery/trade counts."""
import io, os, time
from datetime import timedelta
from pathlib import Path
import numpy as np
import pandas as pd
import requests
from .util import now_ist

NSE_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
               "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
SECTOR_URLS = [
    "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
    "https://nsearchives.nseindia.com/content/indices/ind_niftymicrocap250_list.csv",
    "https://nsearchives.nseindia.com/content/indices/ind_niftysmallcap250list.csv",
]
BHAV_URL = "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{d}.csv"


def split_instruments(inst):
    """Returns (eq_all, eq, idx). eq_all = every NSE_EQ symbol (used to resolve Chartink names);
    eq = real company equities: INE ISIN (so ETFs/fund units are excluded by ISIN, never by name) and,
    when the instrument_type column allows it, only equity series (drops bonds/NCDs)."""
    df = inst.copy()
    sym = "trading_symbol" if "trading_symbol" in df.columns else "symbol"
    df = df.rename(columns={sym: "symbol", "instrument_key": "key"})
    cols = ["symbol", "key", "name", "isin"] + (["instrument_type"] if "instrument_type" in df.columns else [])
    eq_all = df[df["segment"] == "NSE_EQ"].drop_duplicates("symbol")[cols].reset_index(drop=True)
    eq = eq_all[eq_all["isin"].fillna("").str.startswith("INE")]
    if "instrument_type" in eq.columns:
        typed = eq[eq["instrument_type"].isin(["EQ", "BE", "BZ", "SM", "ST"])]
        if len(typed) >= 1500:
            eq = typed
    eq = eq.reset_index(drop=True)
    idx = df[df["segment"] == "NSE_INDEX"][["symbol", "key", "name"]].drop_duplicates("key").reset_index(drop=True)
    return eq_all, eq, idx


def snapshot(up, table, label):
    """One full-market quote sweep -> DataFrame (one row per symbol)."""
    q = up.quotes(table["key"].tolist())
    rows = []
    for r in table.itertuples():
        d = q.get(r.key)
        if d:
            rows.append({"symbol": r.symbol, "key": r.key, **d})
    df = pd.DataFrame(rows)
    df.insert(0, "snap", label)
    df.insert(1, "ts", now_ist().strftime("%H:%M:%S"))
    return df


def breadth(df, label):
    """How many stocks exist / traded / moved - the market backdrop for the day."""
    live = df[df["ltp"] > 0]
    traded = live[live["volume"] > 0]
    return dict(
        snap=label, ts=now_ist().strftime("%H:%M:%S"), instruments=len(df), with_price=len(live), traded=len(traded),
        traded_ge_1cr=int((traded["turnover_cr"] >= 1).sum()), up=int((traded["chg_pct"] > 0).sum()),
        down=int((traded["chg_pct"] < 0).sum()), at_uc=int(traded["at_uc"].sum()), at_lc=int(traded["at_lc"].sum()),
        ge5=int((traded["chg_pct"] >= 5).sum()), ge10=int((traded["chg_pct"] >= 10).sum()),
        ge15=int((traded["chg_pct"] >= 15).sum()), le_m5=int((traded["chg_pct"] <= -5).sum()),
        band20=int((live["band_pct"] >= 19.5).sum()), median_chg=round(float(traded["chg_pct"].median()), 2) if len(traded) else 0.0,
        total_turnover_cr=round(float(traded["turnover_cr"].sum()), 1))


def load_sector_map(cache="data/sector_map.csv", max_age_days=14):
    p = Path(cache)
    if p.exists() and time.time() - p.stat().st_mtime < max_age_days * 86400:
        return pd.read_csv(p).set_index("symbol")["sector"].to_dict()
    rows = []
    for u in SECTOR_URLS:
        try:
            r = requests.get(u, headers=NSE_HEADERS, timeout=25)
            if r.status_code == 200:
                d = pd.read_csv(io.StringIO(r.text))
                d.columns = [c.strip() for c in d.columns]
                rows.append(d[["Symbol", "Industry"]].rename(columns={"Symbol": "symbol", "Industry": "sector"}))
        except Exception:
            continue
    if not rows:
        return pd.read_csv(p).set_index("symbol")["sector"].to_dict() if p.exists() else {}
    m = pd.concat(rows).drop_duplicates("symbol")
    p.parent.mkdir(parents=True, exist_ok=True)
    m.to_csv(p, index=False)
    return m.set_index("symbol")["sector"].to_dict()


def sector_stats(df, sector_map):
    d = df[(df["ltp"] > 0) & (df["volume"] > 0)].copy()
    d["sector"] = d["symbol"].map(sector_map).fillna("UNKNOWN")
    d = d[d["sector"] != "UNKNOWN"]
    if d.empty:
        return pd.DataFrame(columns=["sector", "n", "pct_up", "median_chg", "turnover_cr", "rank"])
    g = d.groupby("sector").agg(n=("symbol", "count"), pct_up=("chg_pct", lambda s: round((s > 0).mean() * 100, 1)),
                                median_chg=("chg_pct", "median"), turnover_cr=("turnover_cr", "sum")).reset_index()
    g["rank"] = g["median_chg"].rank(ascending=False, method="min").astype(int)
    return g.sort_values("rank")


def replica_scan(snaps, bhav, min_vol=0.2, min_price=20.0):
    """Our own version of your Chartink scan from whole-market snapshots: 4 rising closes
    (prev close < 09:20 < 09:25 < 09:30 price) plus relative volume vs the 6-day average.
    Snapshot prices are taken ~10 s after each bar close, so equal/near-equal cases can differ from Chartink."""
    a, b, c = (snaps[k].set_index("symbol") for k in ("0920", "0925", "0930"))
    df = pd.DataFrame({"prev_close": c["prev_close"], "p0920": a["ltp"], "p0925": b["ltp"], "p0930": c["ltp"], "volume": c["volume"]}).dropna()
    df["rise3"] = (df.p0930 > df.p0925) & (df.p0925 > df.p0920) & (df.p0920 > df.prev_close) & (df.prev_close > 0)
    df["vol_avg6"] = [bhav.get(s, {}).get("vol_avg", np.nan) for s in df.index]
    df["vol_ratio"] = (df["volume"] / df["vol_avg6"]).round(3)
    df["passed"] = df.rise3 & (df.vol_ratio >= min_vol) & (df.p0930 >= min_price)
    df["gain_0930"] = ((df.p0930 / df.prev_close - 1) * 100).round(2)
    return df.reset_index().rename(columns={"index": "symbol"})


def load_large_caps(cache="data/large_caps.csv", max_age_days=30):
    """Nifty 100 + Midcap 150 members: the stand-in for 'market cap > 20,000 Cr' when rebuilding past lists."""
    p = Path(cache)
    if p.exists() and time.time() - p.stat().st_mtime < max_age_days * 86400:
        return set(pd.read_csv(p)["symbol"])
    syms = set()
    for u in ("https://nsearchives.nseindia.com/content/indices/ind_nifty100list.csv",
              "https://nsearchives.nseindia.com/content/indices/ind_niftymidcap150list.csv"):
        try:
            r = requests.get(u, headers=NSE_HEADERS, timeout=25)
            if r.status_code == 200:
                d = pd.read_csv(io.StringIO(r.text)); d.columns = [c.strip() for c in d.columns]
                syms |= set(d["Symbol"].astype(str).str.strip())
        except Exception:
            pass
    if syms:
        p.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({"symbol": sorted(syms)}).to_csv(p, index=False)
        return syms
    return set(pd.read_csv(p)["symbol"]) if p.exists() else set()


def load_bhav(n_days=6, today=None):
    """Previous sessions' delivery % and trade counts from NSE bhavcopy (best effort)."""
    today = today or now_ist().date()
    frames, d, tries = [], today - timedelta(days=1), 0
    while len(frames) < n_days and tries < 14:
        tries += 1
        if d.weekday() < 5:
            try:
                r = requests.get(BHAV_URL.format(d=d.strftime("%d%m%Y")), headers=NSE_HEADERS, timeout=25)
                if r.status_code == 200 and len(r.text) > 1000:
                    x = pd.read_csv(io.StringIO(r.text))
                    x.columns = [c.strip().upper() for c in x.columns]
                    x["SERIES"] = x["SERIES"].astype(str).str.strip()
                    x = x[x["SERIES"].isin(["EQ", "BE", "BZ", "SM", "ST"])]
                    x["DATE"] = d
                    for c in ("DELIV_PER", "NO_OF_TRADES", "TTL_TRD_QNTY"):
                        x[c] = pd.to_numeric(x[c], errors="coerce")
                    frames.append(x[["SYMBOL", "DATE", "DELIV_PER", "NO_OF_TRADES", "TTL_TRD_QNTY"]])
            except Exception:
                pass
        d -= timedelta(days=1)
    if not frames:
        return {}
    b = pd.concat(frames).sort_values("DATE")
    out = {}
    for sym, g in b.groupby("SYMBOL"):
        out[sym] = dict(vol_avg=float(g["TTL_TRD_QNTY"].mean()), deliv_prev=float(g["DELIV_PER"].iloc[-1]), deliv_avg=float(g["DELIV_PER"].mean()),
                        trades_prev=float(g["NO_OF_TRADES"].iloc[-1]), trades_avg=float(g["NO_OF_TRADES"].mean()))
    return out
