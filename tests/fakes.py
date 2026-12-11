"""Offline stand-ins for Upstox (raw API-shaped payloads) so the whole pipeline can run without network."""
import numpy as np, pandas as pd
from radar.config import IST
from radar.upstox import parse_quote
from radar.util import now_ist

RNG = np.random.default_rng(7)
# name: (prev, open, ltp_925, avg_daily_vol, first10_vol_ratio, uc_pct, atp_mult, eod_high_pct)
SCEN = {"HPLX": (240.06, 241.54, 259.21, 64000, 1.15, 20, 0.985, 20.1),
        "KOLTEX": (471.7, 495.0, 518.45, 75000, 21.9, 20, 0.99, 11.5),
        "PANAX": (445.2, 447.7, 460.35, 146000, 0.60, 20, 0.995, 5.6),
        "FLATX": (100.0, 100.0, 100.5, 500000, 0.05, 20, 1.0, 1.0)}


class FakeUpstox:
    def __init__(self, n=400):
        names = list(SCEN) + [f"STK{i:03d}" for i in range(n)]
        self.df = pd.DataFrame({"trading_symbol": names, "instrument_key": [f"NSE_EQ|INE{i:05d}01" for i in range(len(names))],
                                "name": [f"{x} Ltd" for x in names], "isin": [f"INE{i:05d}01" for i in range(len(names))],
                                "segment": "NSE_EQ", "instrument_type": "EQ"})
        etf = pd.DataFrame({"trading_symbol": ["GOLDBEES"], "instrument_key": ["NSE_EQ|INF000A01"], "name": ["Gold ETF"],
                            "isin": ["INF000A01"], "segment": "NSE_EQ", "instrument_type": "EQ"})
        ix = pd.DataFrame({"trading_symbol": ["NIFTY 50", "NIFTY IT"], "instrument_key": ["NSE_INDEX|Nifty 50", "NSE_INDEX|Nifty IT"],
                           "name": ["Nifty 50", "Nifty IT"], "isin": None, "segment": "NSE_INDEX", "instrument_type": "INDEX"})
        self.inst = pd.concat([self.df, etf, ix], ignore_index=True)
        self.phase = "morning"
        self.k2s = dict(zip(self.df.instrument_key, self.df.trading_symbol))

    def check(self): return True
    def instruments(self): return self.inst

    def _raw(self, sym, tok):
        if sym in SCEN:
            prev, op, l925, avg, r10, ucp, am, eodh = SCEN[sym]
            ltp = l925 if self.phase == "morning" else prev * (1 + eodh / 100)
            vol = int(avg * r10) if self.phase == "morning" else int(avg * (r10 + 3))
            hi = max(ltp, l925)
        else:
            prev = 100 + RNG.uniform(-5, 50); op = prev * 1.002; ltp = prev * (1 + RNG.normal(0.002, 0.012))
            hi = max(ltp, op) * 1.002; vol = int(RNG.uniform(1e3, 3e5)); ucp, am = 10, 1.0
        uc = round(prev * (1 + ucp / 100), 2)
        return {"instrument_token": tok, "last_price": ltp, "net_change": ltp - prev, "volume": vol, "average_price": ltp * (SCEN[sym][6] if sym in SCEN else 1),
                "total_buy_quantity": 800000 if sym == "HPLX" else 300000, "total_sell_quantity": 400000 if sym == "HPLX" else 350000,
                "upper_circuit_limit": uc, "lower_circuit_limit": round(prev * (1 - ucp / 100), 2),
                "ohlc": {"open": op, "high": hi, "low": min(op, ltp) * 0.998, "close": prev}, "last_trade_time": str(now_ist().date()),
                "depth": {"buy": [{"quantity": 1000 * (i + 1), "price": ltp - 0.05 * i, "orders": 3} for i in range(5)],
                          "sell": [{"quantity": 900 * (i + 1), "price": ltp + 0.05 * (i + 1), "orders": 2} for i in range(5)]}}

    def quotes(self, keys, chunk=500):
        out = {}
        for k in keys:
            if k.startswith("NSE_INDEX"):
                out[k] = parse_quote({"instrument_token": k, "last_price": 25000, "net_change": 50, "volume": 1, "ohlc": {"close": 24950}, "last_trade_time": str(now_ist().date())})
            elif k in self.k2s:
                out[k] = parse_quote(self._raw(self.k2s[k], k))
        return out

    def intraday_candles(self, key, interval="1minute"):
        sym = self.k2s[key]
        prev, op, l925, avg, r10, *_ = SCEN.get(sym, (100, 100, 100.5, 5e5, 0.05))
        base = now_ist().replace(hour=9, minute=15, second=0, microsecond=0)
        rows = []
        tot = avg * r10
        for i in range(30):
            frac = (i + 1) / 10 if i < 10 else 0
            px = op + (l925 - op) * min(1, (i + 1) / 10)
            v = (tot * (0.04 + 0.2 * (i / 9) ** 3) / 1.0) if i < 10 else avg * 0.002
            if sym == "KOLTEX" and i == 9: v = tot * 0.4
            eodpx = prev * (1 + SCEN[sym][7] / 100) if sym in SCEN else px
            px2 = px if i < 10 else px + (eodpx - px) * (i - 9) / 20
            rows.append([(base + pd.Timedelta(minutes=i)).isoformat(), px, px2 * 1.001, min(px, px2) * 0.999, px2, v, 0])
        from radar.upstox import parse_candles
        return parse_candles({"data": {"candles": rows[::-1]}})

    def day_candles(self, key, frm, to):
        sym = self.k2s[key]; prev, *_ , = SCEN.get(sym, (100,))[:1]; avg = SCEN.get(sym, (0, 0, 0, 5e5))[3]
        n = 260; days = pd.bdate_range(end=pd.Timestamp(to), periods=n, tz=IST)
        closes = prev * (1 + np.cumsum(RNG.normal(0, 0.004, n))); closes = closes - closes[-1] + prev
        rows = [[d.isoformat(), c * 0.998, c * 1.01, c * 0.99, c, avg * RNG.uniform(0.7, 1.3), 0] for d, c in zip(days, closes)]
        from radar.upstox import parse_candles
        return parse_candles({"data": {"candles": rows[::-1]}})
