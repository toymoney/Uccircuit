import os, sys, zlib
import numpy as np, pandas as pd
os.environ["RADAR_SIM"] = "1"
sys.path.insert(0, os.path.dirname(__file__))
from fakes import FakeUpstox
from radar import backfill, chartink, analysis, review
from radar.config import IST
from radar.upstox import parse_candles


class FakeHist(FakeUpstox):
    """Synthetic history. signal=True: stocks with heavy opening volume continue +8% (winners). signal=False: pure noise."""
    def __init__(self, signal=True):
        super().__init__(n=60)
        self.signal = signal

    def _strength(self, sym, date):
        return np.random.default_rng(zlib.crc32(f"{sym}{date}".encode())).random()

    def quotes(self, keys, chunk=500):
        return {k: dict(super().quotes([k], chunk).get(k, {}), band_pct=20.0) for k in keys if k in self.k2s}

    def day_candles(self, key, frm, to):
        days = pd.bdate_range(frm, to, tz=IST)
        rows = [[d.isoformat(), 100, 101, 99, 100, 100000, 0] for d in days]
        return parse_candles({"data": {"candles": rows[::-1]}})

    def hist_candles(self, key, interval, frm, to):
        sym, date = self.k2s[key], pd.Timestamp(to).strftime("%Y-%m-%d")
        s = self._strength(sym, date)
        base = pd.Timestamp(date, tz=IST).replace(hour=9, minute=15)
        rng = np.random.default_rng(zlib.crc32(f"{sym}{date}x".encode()))
        win = (s > 0.8) if self.signal else (rng.random() > 0.8)
        rows, px = [], 100.0
        for i in range(375):
            if i < 15:
                px = 100 + 6 * s * (i + 1) / 15
                vol = 100000 / 375 * (0.5 + 12 * s)
            elif i >= 17 and win and i < 90:
                px *= 1.0012
                vol = 300
            else:
                px *= 1 + rng.normal(0, 0.0004)
                vol = 300
            rows.append([(base + pd.Timedelta(minutes=i)).isoformat(), px, px * 1.0006, px * 0.9994, px, vol, 0])
        return parse_candles({"data": {"candles": rows[::-1]}})


def _lists(up, n_days=12, n=14):
    syms = list(up.df["trading_symbol"])[4:]
    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(end=pd.Timestamp.today() - pd.Timedelta(days=1), periods=n_days)]
    return {d: [[s, 100.0, "Smallcap", "Industrials"] for s in np.random.default_rng(zlib.crc32(d.encode())).choice(syms, n, replace=False)] for d in days}


def test_backfill_finds_real_signal(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sent = []
    monkeypatch.setattr(backfill, "tg", lambda t: sent.append(t))
    backfill.run_backfill(FakeHist(signal=True), lists=_lists(FakeHist()))
    txt = (tmp_path / "data/history/report.txt").read_text()
    ds = pd.read_csv(tmp_path / "data/history/dataset.csv")
    assert ds["date"].nunique() == 12 and {"win", "y5", "vol_ratio_925", "since_ref_pct"} <= set(ds.columns)
    best = txt.split("Best single feature")[1].split("\n")[0]
    assert ("Positive expected return" in txt or "Better than random" in txt) and "Expected return per trade" in txt and any(k in best for k in ("vol_ratio_925", "max_1m_ratio", "gain_925", "turnover_cr", "clv_925"))
    again = len(pd.read_csv(tmp_path / "data/history/dataset.csv"))
    backfill.run_backfill(FakeHist(signal=True), lists=_lists(FakeHist()))          # idempotent: nothing is added twice
    assert len(pd.read_csv(tmp_path / "data/history/dataset.csv")) == again


def test_backfill_is_honest_when_there_is_no_signal(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(backfill, "tg", lambda t: None)
    backfill.run_backfill(FakeHist(signal=False), lists=_lists(FakeHist(), n_days=10))
    txt = (tmp_path / "data/history/report.txt").read_text()
    assert "NO reliable edge" in txt


def test_entry_outcome_stop_before_target():
    base = pd.Timestamp("2026-12-10 09:32", tz=IST)
    rows = [[(base + pd.Timedelta(minutes=i)).isoformat(), 100, h, l, 100, 1, 0] for i, (h, l) in enumerate([(101, 99), (101, 97), (106, 100)])]
    mc = parse_candles({"data": {"candles": rows[::-1]}})
    o = review.entry_outcome(mc, base, 100.0, 95.0, 0)
    assert o["y5"] == 1 and o["win"] == 0 and o["stop_first"] == 1       # -2.5% was touched before +5%
