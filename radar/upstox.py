"""Thin Upstox REST client (market data only)."""
import gzip, json, time, urllib.parse
import pandas as pd
import requests
from .config import IST

BASE = "https://api.upstox.com"
INSTR_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"


class TokenError(RuntimeError):
    pass


def _f(x, d=0.0):
    try:
        return float(x) if x is not None else d
    except Exception:
        return d


STD_BANDS = (2, 5, 10, 20)


def snap_band(uc, refs):
    """Circuit limit is computed from the latest close (previous close in market hours, today's close after hours),
    so test every reference and snap to the nearest standard band. 0.0 = no standard band found."""
    best = None
    for r in refs:
        if r and r > 0 and uc > 0:
            b = (uc / r - 1) * 100
            for s in STD_BANDS:
                if abs(b - s) < 0.7 and (best is None or abs(b - s) < best[0]):
                    best = (abs(b - s), float(s))
    return best[1] if best else 0.0


def parse_quote(q):
    """Flatten one Upstox full-market-quote object into a record of numbers."""
    ohlc, depth = q.get("ohlc") or {}, q.get("depth") or {}
    buy, sell = depth.get("buy") or [], depth.get("sell") or []
    ltp = _f(q.get("last_price"))
    nc = q.get("net_change")
    ohlc_close = _f(ohlc.get("close"))
    prev = ltp - _f(nc) if (nc is not None and ltp > 0) else ohlc_close
    if prev <= 0:
        prev = ohlc_close
    op, hi, lo = _f(ohlc.get("open")), _f(ohlc.get("high")), _f(ohlc.get("low"))
    hi = max(hi, ltp)
    lo = min(lo, ltp) if lo > 0 else ltp
    vol = int(_f(q.get("volume")))
    atp = _f(q.get("average_price"))
    bq, sq = int(_f(q.get("total_buy_quantity"))), int(_f(q.get("total_sell_quantity")))
    uc, lc = _f(q.get("upper_circuit_limit")), _f(q.get("lower_circuit_limit"))

    def lv(side, i, k):
        return _f(side[i].get(k)) if len(side) > i else 0.0

    b1p, b1q, a1p, a1q = lv(buy, 0, "price"), lv(buy, 0, "quantity"), lv(sell, 0, "price"), lv(sell, 0, "quantity")
    px = atp if atp > 0 else ltp
    return dict(
        instrument_token=q.get("instrument_token", ""), ltp=ltp, open=op, high=hi, low=lo,
        prev_close=round(prev, 2), ohlc_close=ohlc_close, volume=vol, atp=atp,
        buy_qty=bq, sell_qty=sq, uc=uc, lc=lc,
        chg_pct=round((ltp / prev - 1) * 100, 2) if prev > 0 and ltp > 0 else 0.0,
        gap_pct=round((op / prev - 1) * 100, 2) if prev > 0 and op > 0 else 0.0,
        band_pct=snap_band(uc, (prev, ohlc_close, ltp)), band_raw_pct=round((uc / prev - 1) * 100, 1) if prev > 0 and uc > 0 else 0.0,
        room_to_uc_pct=round((uc / ltp - 1) * 100, 2) if uc > 0 and ltp > 0 else 0.0,
        at_uc=bool(uc > 0 and ltp >= uc - 0.005), at_lc=bool(lc > 0 and 0 < ltp <= lc + 0.005),
        turnover_cr=round(vol * px / 1e7, 3),
        clv=round((ltp - lo) / (hi - lo), 2) if hi > lo else 1.0,
        ltp_vs_atp_pct=round((ltp / atp - 1) * 100, 2) if atp > 0 and ltp > 0 else 0.0,
        ba_ratio=round(bq / sq, 2) if sq > 0 else (99.0 if bq > 0 else 0.0),
        b1p=b1p, b1q=b1q, a1p=a1p, a1q=a1q,
        bid5_qty=sum(_f(x.get("quantity")) for x in buy[:5]), ask5_qty=sum(_f(x.get("quantity")) for x in sell[:5]),
        bid5_orders=sum(_f(x.get("orders")) for x in buy[:5]), ask5_orders=sum(_f(x.get("orders")) for x in sell[:5]),
        spread_pct=round((a1p - b1p) / ltp * 100, 3) if a1p > 0 and b1p > 0 and ltp > 0 else 0.0,
        ltt=str(q.get("last_trade_time", "")),
    )


def parse_candles(resp):
    rows = (resp.get("data") or {}).get("candles") or []
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume", "oi"][:len(rows[0])] if rows else None)
    if df.empty:
        return pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"])
    df["ts"] = pd.to_datetime(df["ts"], utc=True).dt.tz_convert(IST)
    return df.sort_values("ts").reset_index(drop=True)[["ts", "open", "high", "low", "close", "volume"]]


class Upstox:
    def __init__(self, token):
        self.s = requests.Session()
        self.s.headers.update({"Accept": "application/json", "Authorization": f"Bearer {token}"})

    def _get(self, url, params=None, tries=4):
        last = ""
        for i in range(tries):
            r = self.s.get(url, params=params, timeout=25)
            if r.status_code == 200:
                return r.json()
            last = f"{r.status_code}: {r.text[:200]}"
            if r.status_code == 401:
                raise TokenError(last)
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * (i + 1))
                continue
            break
        raise RuntimeError(last)

    def check(self):
        try:
            return bool(self.quotes(["NSE_INDEX|Nifty 50"]))
        except Exception:
            return False

    def instruments(self):
        r = requests.get(INSTR_URL, timeout=90)
        r.raise_for_status()
        return pd.DataFrame(json.loads(gzip.decompress(r.content)))

    def quotes(self, keys, chunk=500):
        """Full market quotes (LTP, volume, ATP, depth, circuits) keyed by instrument_token."""
        out = {}
        keys = list(dict.fromkeys(keys))
        for size in (chunk, 100, 50):          # shrink chunk if the API rejects big batches
            out, ok = {}, True
            for i in range(0, len(keys), size):
                try:
                    j = self._get(f"{BASE}/v2/market-quote/quotes", {"instrument_key": ",".join(keys[i:i + size])})
                except TokenError:
                    raise
                except RuntimeError as e:
                    if str(e).startswith("400") and size > 50:
                        ok = False
                        break
                    continue
                for k, q in (j.get("data") or {}).items():
                    tok = q.get("instrument_token") or k.replace(":", "|")
                    out[tok] = parse_quote(q)
            if ok:
                return out
        return out

    def intraday_candles(self, key, interval="1minute"):
        k = urllib.parse.quote(key, safe="")
        return parse_candles(self._get(f"{BASE}/v2/historical-candle/intraday/{k}/{interval}"))

    def hist_candles(self, key, interval, frm, to):
        k = urllib.parse.quote(key, safe="")
        return parse_candles(self._get(f"{BASE}/v2/historical-candle/{k}/{interval}/{to}/{frm}"))

    def day_candles(self, key, frm, to):
        return self.hist_candles(key, "day", frm, to)
