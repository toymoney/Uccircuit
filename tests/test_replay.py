import os, sys, zlib, json
import numpy as np, pandas as pd
os.environ["RADAR_SIM"] = "1"
sys.path.insert(0, os.path.dirname(__file__))
from fakes import FakeUpstox
from radar import replay, universe
from radar.config import IST
from radar.upstox import parse_candles


class FakeReplay(FakeUpstox):
    def __init__(self):
        super().__init__(n=50)

    def strength(self, sym, date):
        return np.random.default_rng(zlib.crc32(f"{sym}{date}".encode())).random()

    def quotes(self, keys, chunk=500):
        return {k: dict(super().quotes([k], chunk).get(k, {}), band_pct=20.0) for k in keys if k in self.k2s}

    def day_candles(self, key, frm, to):
        days = pd.bdate_range(frm, to, tz=IST)
        return parse_candles({"data": {"candles": [[d.isoformat(), 100, 101, 99, 100, 100000, 0] for d in days][::-1]}})

    def hist_candles(self, key, interval, frm, to):
        sym, rows = self.k2s[key], []
        for day in pd.bdate_range(frm, to):
            date = day.strftime("%Y-%m-%d"); s = self.strength(sym, date)
            base = pd.Timestamp(date, tz=IST).replace(hour=9, minute=15)
            win = s > 0.92
            for i in range(375):
                if s > 0.75 and i < 15:
                    px, vol = 100 + 5 * (i // 5 + 1), 1000        # three rising 5-min bars on heavy volume
                elif s > 0.75 and win and 17 <= i < 90:
                    px, vol = 115 + 0.15 * (i - 17), 100          # winners keep going
                elif s > 0.75:
                    px, vol = 115, 100
                else:
                    px, vol = 100.0 + 0.0001 * i, 100             # flat: never passes the strict rules
                rows.append([(base + pd.Timedelta(minutes=i)).isoformat(), px, px * 1.0005, px * 0.9995, px, vol, 0])
        return parse_candles({"data": {"candles": rows[::-1]}})


def test_scan_rule_and_replay_pipeline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    up = FakeReplay()
    sent = []
    monkeypatch.setattr(replay, "tg", lambda t: sent.append(t))
    monkeypatch.setattr(universe, "load_large_caps", lambda *a, **k: set())
    monkeypatch.setattr(universe, "load_bhav", lambda *a, **k: {})
    syms = list(up.df["trading_symbol"])[4:]
    # one "real" Chartink list to validate the rebuild against
    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(end=pd.Timestamp.today() - pd.Timedelta(days=1), periods=8)]
    # a stock that also rallied the day before closed at 115 yesterday, so today's 'rise from the previous close' correctly fails
    truth = [s for s in syms if up.strength(s, days[-1]) > 0.75 and up.strength(s, days[-2]) <= 0.75]
    (tmp_path / "data/history").mkdir(parents=True)
    json.dump({days[-1]: dict(symbols=truth, meta={})}, open(tmp_path / "data/history/lists.json", "w"))
    replay.run_replay(up, n_days=8, symbols=syms)
    ds = pd.read_csv(tmp_path / "data/history/replay_dataset.csv")
    assert ds["date"].nunique() >= 6 and len(ds) > 20
    for r in ds.itertuples():                                   # only stocks that satisfy the rule were flagged
        assert up.strength(r.symbol, r.date) > 0.75
    txt = (tmp_path / "data/history/replay_report.txt").read_text()
    assert "100% of real list found" in txt and "REPLAY" in txt and "Verdict" in txt


class FakeReplayGaps(FakeReplay):
    """Some stocks have no data in the older window (new listings / suspended): the case that crashed the first live run."""
    def hist_candles(self, key, interval, frm, to):
        if self.k2s[key][-1] in "02468" and pd.Timestamp(frm) < pd.Timestamp.today() - pd.Timedelta(days=22):
            return parse_candles({"data": {"candles": []}})
        return super().hist_candles(key, interval, frm, to)


def test_replay_survives_empty_windows_and_bad_stocks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    up = FakeReplayGaps()
    monkeypatch.setattr(replay, "tg", lambda t: None)
    monkeypatch.setattr(universe, "load_large_caps", lambda *a, **k: set())
    monkeypatch.setattr(universe, "load_bhav", lambda *a, **k: {})
    boom = up.df["trading_symbol"].iloc[10]
    orig = up.hist_candles
    up.hist_candles = lambda key, *a, **k: (_ for _ in ()).throw(ValueError("bad")) if up.k2s[key] == boom else orig(key, *a, **k)
    syms = list(up.df["trading_symbol"])[4:24]
    replay.run_replay(up, n_days=30, symbols=syms)
    txt = (tmp_path / "data/history/replay_report.txt").read_text()
    assert "20 stocks scanned" in txt and "Verdict" in txt
