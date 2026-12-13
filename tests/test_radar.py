import json, os, sys
import numpy as np, pandas as pd
os.environ["RADAR_SIM"] = "1"
sys.path.insert(0, os.path.dirname(__file__))
from fakes import FakeUpstox
from radar import chartink, events, universe, features, scoring, review, main
from radar.upstox import parse_quote


def test_parse_quote_fields():
    q = parse_quote(FakeUpstox()._raw("HPLX", "t"))
    assert q["prev_close"] == 240.06 and q["band_pct"] == 20.0 and q["ba_ratio"] == 2.0
    assert q["bid5_qty"] == 15000 and q["ask5_qty"] == 13500 and q["room_to_uc_pct"] > 10


def test_extract_symbols_formats():
    flat = [["HPL", 259.2, "Smallcap", "Chemicals"], ["IRCON", 109.8, "Midcap", "Services"]]
    assert chartink.extract_symbols(flat)[0] == ["HPL", "IRCON"]
    dicts = [{"nsecode": "HPL", "close": 1}, {"nsecode": "RKFORGE"}]
    assert chartink.extract_symbols(dicts)[0] == ["HPL", "RKFORGE"]
    plain = ["HPL", "Smallcap", "DEFENCE", "GOLDTECH"]
    syms, drop = chartink.extract_symbols(plain)
    assert "GOLDTECH" in syms and "DEFENCE" in drop       # old bug: GOLDTECH was wrongly dropped as an ETF


def test_find_row_picks_today_925():
    ts = [1765338900000, 1765342500000]    # epoch ms
    from radar.chartink import parse_ts
    d = parse_ts(ts[0]).strftime("%Y-%m-%d")
    pl = {"metaData": [{"tradeTimes": ts}], "aggregatedStockList": [[["AAA", 1.0]], [["BBB", 2.0]]]}
    hh, mm = parse_ts(ts[0]).hour, parse_ts(ts[0]).minute
    lab, bucket, _ = chartink.find_row(pl, d, hh, mm)
    assert lab and bucket == [["AAA", 1.0]]


def test_etf_excluded_by_isin_not_name():
    eq_all, eq, idx = universe.split_instruments(FakeUpstox().instruments())
    assert "GOLDBEES" in set(eq_all.symbol) and "GOLDBEES" not in set(eq.symbol) and len(idx) == 2


def _row(name, up):
    sc = __import__("fakes").SCEN[name]
    prev, op, l925 = sc[0], sc[1], sc[2]
    s1 = parse_quote(up._raw(name, "t"))
    dc, mc = up.day_candles(up.df.set_index("trading_symbol").loc[name, "instrument_key"], "", "2026-12-09"), up.intraday_candles(up.df.set_index("trading_symbol").loc[name, "instrument_key"])
    from radar.util import at
    return main.assemble(name, name, s1, s1, dc, mc, at("09:25"), dict(sector="X", sector_median_chg=1.2, sector_rank=2), None, None)


def test_gates_hpl_pass_blowoff_and_weak_fail():
    up = FakeUpstox()
    r = {n: scoring.evaluate(_row(n, up)) for n in ("HPLX", "KOLTEX", "PANAX", "FLATX")}
    assert r["HPLX"]["passed"], r["HPLX"]["fails"]
    assert not r["KOLTEX"]["passed"] and "blow-off" in r["KOLTEX"]["fails"]
    assert r["KOLTEX"]["relaxed_passed"] and not r["PANAX"]["relaxed_passed"]     # only the single-example guards blocked KOLTEX
    assert not r["PANAX"]["passed"] and not r["FLATX"]["passed"]


def test_features_spike_and_vwap():
    up = FakeUpstox()
    mc = up.intraday_candles(up.df.set_index("trading_symbol").loc["KOLTEX", "instrument_key"])
    from radar.util import at
    f = features.intraday_features(mc, at("09:25"), 75000)
    assert f["spike_minute"] == "09:24" and f["max_1m_ratio"] > 50 and 0 < f["clv_925"] <= 1


def test_auc():
    assert review.auc([5, 6, 7], [1, 2, 3]) == 1.0 and review.auc([1, 2], [1, 2]) == 0.5
    t, tab = review.lift(pd.DataFrame({"y15": [0] * 20 + [1] * 5, "vol_ratio_925": list(range(20)) + [30] * 5}))
    assert tab.iloc[0]["feature"] == "vol_ratio_925" and tab.iloc[0]["auc"] == 1.0
    assert "not enough" in review.lift(pd.DataFrame({"y15": [0, 1]}))[0]


def test_end_to_end_morning_and_eod(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    up = FakeUpstox()
    bucket = [["HPLX", 259.2, "Smallcap", "x"], ["KOLTEX", 518.4, "Smallcap", "x"], ["PANAX", 460.3, "Smallcap", "x"],
              ["FLATX", 100.5, "Smallcap", "x"], ["NOTREAL", 5.0, "Smallcap", "x"]]
    monkeypatch.setattr(chartink, "poll_925", lambda *a, **k: dict(label="x", bucket=bucket, diag={"n_payloads": 1, "labels_seen": []}, polls=3, found_at="09:31:10"))
    monkeypatch.setattr(events, "gather_all", lambda syms, names: ({s: dict(catalyst_score=2 if s == "HPLX" else 0, headlines="HPLX bags order" if s == "HPLX" else "") for s in syms}, {s: {} for s in syms}, dict(news_ok=4, nse_ok=0, n=len(syms))))
    monkeypatch.setattr(universe, "load_sector_map", lambda *a, **k: {"HPLX": "Electricals", "KOLTEX": "Realty"})
    monkeypatch.setattr(universe, "load_bhav", lambda *a, **k: {"HPLX": dict(deliv_prev=55.0)})
    sent = []
    monkeypatch.setattr(main, "tg", lambda t: sent.append(t))
    main.run_morning(up)
    d = next((tmp_path / "data").glob("20*"))
    for f in ("universe_0925.csv.gz", "indices_0925.csv", "breadth.csv", "sectors_0925.csv", "chartink_list.json", "chartink_raw_bucket.json", "features_0925.csv", "pick.json", "watch_ticks.csv"):
        assert (d / f).exists(), f
    assert json.load(open(d / "pick.json"))["pick"] == "HPLX"
    lst = json.load(open(d / "chartink_list.json")); assert lst["unmatched"] == ["NOTREAL"]
    assert "PICK (experimental): HPLX" in sent[0] and "Market:" in sent[0]
    up.phase = "eod"; sent.clear()
    main.run_eod(up)
    assert (d / "outcomes.csv").exists() and (tmp_path / "data/master_features.csv").exists()
    out = pd.read_csv(d / "outcomes.csv").set_index("symbol")
    assert out.loc["HPLX", "y15"] == 1 and out.loc["KOLTEX", "y15"] == 0
    print("\n".join(sent))


def test_band_snaps_after_hours_artifact():
    # real values from the live self-test (run after the close): ohlc.close == ltp, limit computed from that close
    q = parse_quote({"instrument_token": "t", "last_price": 170.24, "net_change": 5.13, "volume": 1, "average_price": 173.67,
                     "upper_circuit_limit": 204.28, "lower_circuit_limit": 136.2, "ohlc": {"close": 170.24}})
    assert q["prev_close"] == 165.11 and q["band_pct"] == 20.0 and q["band_raw_pct"] == 23.7
    q2 = parse_quote({"instrument_token": "t", "last_price": 12.35, "net_change": 0.15, "upper_circuit_limit": 13.55, "ohlc": {"close": 12.35}})
    assert q2["band_pct"] == 10.0
    q3 = parse_quote({"instrument_token": "t", "last_price": 26.96, "net_change": -1.11, "upper_circuit_limit": 32.35, "ohlc": {"close": 26.96}})
    assert q3["band_pct"] == 20.0


def test_extract_meta_marketcap_sector_columns():
    flat = [["AZAD", "Midcap", "Aerospace & Defence"], ["HPL", "Smallcap", "Industrials"]]
    m = chartink.extract_meta(flat, ["AZAD", "HPL"])
    assert m["AZAD"] == {"cap": "Midcap", "sector": "Aerospace & Defence"} and m["HPL"]["sector"] == "Industrials"
    one_list = ["AZAD", 10.5, "Midcap", "Aerospace & Defence", "HPL", 259.2, "Smallcap", "Industrials"]
    assert chartink.extract_meta(one_list, ["AZAD", "HPL"])["HPL"]["cap"] == "Smallcap"


def test_replica_scan_three_rising_bars_plus_volume():
    def snap(p, vol):
        return pd.DataFrame({"symbol": ["UP", "FLAT", "DIP", "THIN"], "prev_close": [100.0] * 4, "ltp": p, "volume": vol})
    snaps = {"0920": snap([101, 101, 101, 101], [1e4] * 4), "0925": snap([102, 101, 100.5, 102], [2e4] * 4),
             "0930": snap([104, 101, 103, 103], [5e4, 5e4, 5e4, 10])}
    bhav = {s: dict(vol_avg=1e5) for s in ("UP", "FLAT", "DIP", "THIN")}
    r = universe.replica_scan(snaps, bhav).set_index("symbol")
    assert list(r[r.passed].index) == ["UP"]            # FLAT not rising, DIP dipped at 9:25, THIN has no volume
    assert r.loc["UP", "vol_ratio"] == 0.5 and r.loc["UP", "gain_0930"] == 4.0


def test_fallback_to_own_scan_when_chartink_late(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    up = FakeUpstox()
    monkeypatch.setattr(chartink, "poll_925", lambda *a, **k: None)
    monkeypatch.setattr(main, "REPLICA_FALLBACK_PICK", True)
    monkeypatch.setattr(universe, "replica_scan", lambda snaps, bhav, mv=0.2: pd.DataFrame(
        {"symbol": ["HPLX", "FLATX"], "rise3": True, "passed": True, "vol_ratio": [1.1, 0.1]}))
    monkeypatch.setattr(events, "gather_all", lambda syms, names: ({s: dict(catalyst_score=0, headlines="") for s in syms}, {s: {} for s in syms}, dict(news_ok=0, nse_ok=0, n=len(syms))))
    monkeypatch.setattr(universe, "load_sector_map", lambda *a, **k: {})
    monkeypatch.setattr(universe, "load_bhav", lambda *a, **k: {})
    sent = []
    monkeypatch.setattr(main, "tg", lambda t: sent.append(t))
    main.run_morning(up)
    d = next((tmp_path / "data").glob("20*"))
    pk = json.load(open(d / "pick.json"))
    assert pk["fallback"] is True and pk["pick"] == "HPLX"
    assert "FALLBACK" in sent[0] and "own scan 2" in sent[0]
    feat = pd.read_csv(d / "features_0925.csv")
    assert set(feat["source"]) == {"replica"} and feat["eligible"].all()


def test_message_marks_ineligible_and_late(tmp_path, monkeypatch):
    rows = [dict(symbol="SGRL", score=64.7, passed=True, fails="", eligible=False, source="replica"),
            dict(symbol="HPL", score=63.3, passed=False, fails="gap 4.16%>3.0 blow-off risk", eligible=True)]
    b = dict(traded=10, instruments=20, up=5, down=5, at_uc=1, ge10=1, band20=14)
    msg = main.morning_message(dict(found_at="10:07:27", polls=1), ["HPL"], ["HPL", "ODD"], ["ODD"], b, None, [], rows,
                               dict(news_ok=1, nse_ok=1, n=1, nsq_err=["a", "b", "c"]), ["SGRL"], False, {}, 2400)
    assert "snapshots 2400s after schedule" in msg and "unmatched: ODD" in msg
    assert "HPL (63.3): gap" in msg and "score below minimum" not in msg
    assert "Own-scan only (not on Chartink, not pick-eligible): SGRL 64.7" in msg


def test_watchdog_decisions():
    from datetime import datetime
    from radar import watchdog as w
    from radar.config import IST
    t = lambda h, m, day=11: datetime(2026, 12, day, h, m, tzinfo=IST)         # 11 Dec 2026 = Friday
    run = dict(morning=False, eod=False)
    assert w.decide(t(9, 3), set(), {}, run) == []                              # primary cron gets a few minutes of grace
    assert w.decide(t(9, 10), set(), {}, run) == ["morning"]                    # never started -> start it
    assert w.decide(t(9, 10), set(), {}, dict(morning=True, eod=False)) == []   # running or queued -> leave it
    assert w.decide(t(9, 40), {"morning_done.txt"}, {}, run) == []
    assert w.decide(t(9, 40), set(), {"morning": 3}, run) == []                 # retries exhausted
    assert w.decide(t(15, 50), {"morning_done.txt"}, {}, run) == ["eod"]
    assert w.decide(t(15, 50), {"morning_done.txt", "eod_done.txt"}, {}, run) == []
    assert w.decide(t(9, 10, day=12), set(), {}, run) == []                     # Saturday


def test_morning_is_resumable_and_idempotent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    up = FakeUpstox()
    bucket = [["HPLX", 259.2, "Smallcap", "x"], ["KOLTEX", 518.4, "Smallcap", "x"]]
    calls = []
    monkeypatch.setattr(chartink, "poll_925", lambda *a, **k: calls.append(1) or dict(label="x", bucket=bucket, diag={}, polls=1, found_at="09:31:00"))
    monkeypatch.setattr(events, "gather_all", lambda syms, names: ({s: dict(catalyst_score=0, headlines="") for s in syms}, {s: {} for s in syms}, dict(news_ok=0, nse_ok=0, n=len(syms))))
    monkeypatch.setattr(universe, "load_sector_map", lambda *a, **k: {})
    monkeypatch.setattr(universe, "load_bhav", lambda *a, **k: {})
    sent = []
    monkeypatch.setattr(main, "tg", lambda t: sent.append(t))
    main.run_morning(up)
    d = next((tmp_path / "data").glob("20*"))
    assert (d / "morning_done.txt").exists() and len(calls) == 1 and len(sent) == 1
    main.run_morning(up)                                   # already done -> nothing happens
    assert len(calls) == 1 and len(sent) == 1
    (d / "morning_done.txt").unlink()                      # simulate a crash after features were saved
    ticks_before = len(pd.read_csv(d / "watch_ticks.csv"))
    main.run_morning(up)                                   # resume: no new Chartink poll, no second PICK message, tape continues
    assert len(calls) == 1 and len(sent) == 1 and (d / "morning_done.txt").exists()
    assert len(pd.read_csv(d / "watch_ticks.csv")) > ticks_before


def test_strict_mode_never_picks_without_backtest_row(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    up = FakeUpstox()
    monkeypatch.setattr(chartink, "poll_925", lambda *a, **k: None)
    monkeypatch.setattr(universe, "replica_scan", lambda snaps, bhav, mv=0.2: pd.DataFrame(
        {"symbol": ["HPLX"], "rise3": True, "passed": True, "vol_ratio": [1.1]}))
    monkeypatch.setattr(universe, "load_sector_map", lambda *a, **k: {})
    monkeypatch.setattr(universe, "load_bhav", lambda *a, **k: {})
    sent = []
    monkeypatch.setattr(main, "tg", lambda t: sent.append(t))
    main.run_morning(up)
    d = next((tmp_path / "data").glob("20*"))
    assert len(sent) == 1 and "BACKTEST 9:25 row did not appear" in sent[0] and "No pick" in sent[0]
    assert not (d / "pick.json").exists() and (d / "morning_done.txt").exists()
