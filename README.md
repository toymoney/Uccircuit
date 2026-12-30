# UC hunter — S1 + S2 + uc-radar in one repo

Everything runs from **one workflow** (`.github/workflows/daily.yml`), fully automatic, Mon-Fri. Telegram gets only short BUY lines. One set of secrets: `UPSTOX_ACCESS_TOKEN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` (the Upstox token is the only thing that can need refreshing).

| Telegram message | From | When |
|---|---|---|
| `BUY X for UC — S1` | S1 with the bid/ask >= 1.5 filter (1 a day) | 09:17-09:30 |
| `BUY X for UC — S1 no-BA` | same S1 rules without bid/ask; never the stock S1 already sent (1 a day) | 09:17-09:30 |
| S2 alert | S2 institutional UC scanner | 09:16-13:32 |
| `BUY X for UC` | uc-radar 9:25 list + whole-market sweep (max 4 a day: at most 2 before 10:00, so 2 stay free for later movers) | until 15:15 |

Schedule (IST): 08:30 morning start, 08:55 backup start, 15:48 EOD, 16:18 backup EOD. A Cloudflare Worker (`uc-watchdog`, code in `cloudflare-watchdog/worker.js`, free plan) checks every 5 minutes on Cloudflare's own clock: if GitHub has not started the morning run by 08:50 or it stopped before 15:10, or the EOD run is missing at 16:05, it starts it and sends one Telegram line. Silent when all is well. Each of the three jobs has its own lock, resumes after a crash, and skips work that is already done.

## What is recorded (for later analysis)
- `records/s1_scans.csv` — every stock that reached S1's checks, in every scan (~25 s apart): price, gain, gap, volume ratio, turnover, CLV, ATP, bid/ask, depth, room to UC, 5-day return, 1-min candle check, score, every reason it was blocked, and whether it passed S1 and S1 no-BA.
- `records/s1_eod_outcomes.csv` — EOD result of every stock in `s1_scans`: first time and price seen, passed S1 / no-BA, alerted by, day high/low/close, UC hit, max gain from first seen.
- `records/chartink_925_alerts_log.csv` (strategy `S1_DIRECT_V81` or `S1_NO_BIDASK`), `records/chartink_925_audit.csv`, `morning_925_watchlist.json` (alerts, silent tracking: highest/lowest after alert, time of +5%, UC, -2.5%).
- `records/s2_*.csv` — S2 alerts, audit, universe.
- `data/YYYY-MM-DD/` — uc-radar: whole-market snapshots at 09:20, 09:25, 09:30, 09:45, 10:30, then every 30 min 11:00-15:00, 15:15 and EOD; `alerts.csv` with the price, gain, room to UC, turnover and source of every BUY; `alert_outcomes.csv` (best/worst move and close after each BUY); 1-min candles of every 15%+ mover and every alerted stock; `data/alert_shadow.csv` — every alert of every strategy (radar, S1, S1 no-BA, S2) replayed at EOD on 1-min candles: buy at the alert vs limit 1/1.5/2% below (20 min) vs wait 3 min and buy only on a break above the alert-time high; +5% target / -2.5% stop, plus the dip and rise in the first 15 min after each alert (every NSE stock: price, volume, ATP, buy/sell qty, top-5 depth, circuits), sector and index flows, breadth, the Chartink 9:25 list, per-minute ticks, 1-min candles, alerts, outcomes, 15%+ movers.
- `archive/sniper/` — retired S3, S4 and one-off studies from the old chartink-925-sniper repo (their records are in `records/`).

---

## uc-radar details
# uc-radar — record everything about the 9:25 AM Chartink list, find the 1 stock that can run 15-20%

Fully automatic. No dashboards. Status/alerts/review go to **Telegram only**; raw data is committed to `data/YYYY-MM-DD/` for later study.

## What it does each trading day
| Time (IST) | Job | What happens |
|---|---|---|
| 09:05 | `radar-morning` | token check, instrument list, sector map, NSE delivery/trade-count history |
| 09:25:10 and 09:30:10 | | **whole-market snapshots** (09:30:10 = the reference state, because Chartink's "9:25 am" row is the 9:25-9:30 candle) (every NSE equity: LTP, volume, ATP, total buy/sell qty, top-5 depth + order counts, circuits) + all NSE indices (sector flows) + breadth counts |
| 09:29:30→10:15 | | polls Chartink **Backtest** only, every 30 s, until today's `9:25 am` row appears (free plan = delayed) |
| on list | | per stock: daily technicals, opening-minutes tape (1-min volume spikes, VWAP, acceleration), order book, circuit band, sector rank, news + NSE announcements/board meetings/corporate actions, prev-day delivery % → gates + score → **Telegram: PICK or NO TRADE** |
| →10:45 | | per-minute order-book recording of the whole list; Telegram on UC lock / pick target / pick stop; extra market snapshots 09:45 and 10:30 |
| 15:50 | `radar-eod` | final snapshot, full-day 1-min candles, outcomes, **scanner recall** (how many ≥15% movers market-wide were on your list), what gate rejected each winner, feature-lift review, CSVs sent to Telegram |

## Do I run anything by hand? No.
Three workflows, all automatic (GitHub cron is UTC-only; the table gives the IST time, and the code + logs use IST):

| Workflow | Runs (IST, Mon-Fri) | Cron (UTC) |
|---|---|---|
| `radar-morning` | 09:05 -> about 10:45 | `35 3 * * 1-5` |
| `radar-eod` | 15:50 | `20 10 * * 1-5` |
| `radar-watchdog` | every 10 min, 08:30-16:20 | `*/10 3-10 * * 1-5` |

The watchdog restarts the morning job (from 09:08 until 13:00) or the EOD job (15:45-19:00) if it is not running and has not finished: cron dropped or late, crash, cancelled, or job time limit. Jobs are resumable: they continue from the files already recorded (snapshots, Chartink list, features, alert state), so a restart neither loses data nor repeats Telegram messages. Each job also ends with an `always()` step that commits whatever was recorded. Up to 3 automatic restarts per job per day, then one Telegram message asking for a look.
Only manual item: the Upstox token (below). A scheduled run that starts after 09:22 is left to the watchdog; manual `check` runs are optional.
GitHub disables scheduled workflows in a repo with no activity for 60 days; the daily data commits keep it active, but if you ever get GitHub's "scheduled workflows disabled" email, re-enable them once.

## Chartink source: backtest 9:25 row only
The radar reads only the `<today> 9:25 am` row of the scan's **Backtest Results** table (it taps that button like you do). It never reads the live "Run Scan" page, which keeps changing and gave wrong names in the old script. If the row hasn't appeared by 10:30 there is no pick that day (the end-of-day job fetches the row for the review). `REPLICA_FALLBACK_PICK` in `config.py` can allow picking from our own scan instead, but it is off.

## Can ONE stock be picked from the 9:25 list? (history backfill)
`radar-backfill` (Saturdays 11:00 IST, or run once by hand; needs a valid Upstox token that day) replays every past 9:25 backtest row the Chartink page still holds, pulls each stock's 1-minute candles, and measures what happened after ~9:32: success = +5% before -2.5%. It reports days with at least one winner, the random-pick hit rate, the best single feature, a leave-one-day-out combined ranking (no peeking), and the current rule. Verdict is "EVIDENCE of an edge" only if the honest top-1 range beats the random rate. Files: `data/history/{dataset,lists,feature_auc,per_day,report}`.

## Getting enough days: `radar-replay`
Chartink's backtest page only keeps the last ~2 sessions, so `radar-backfill` alone gives 2 days. `radar-replay` rebuilds ~40 past days of your scan from Upstox 1-minute candles (3 rising 5-min closes + volume above its 15-bar average; Nifty 100 + Midcap 150 dropped as the stand-in for market cap < 20,000 Cr) and runs the same report. It prints how much of each REAL list it recovered, so you can see how faithful the rebuild is. Start it once by hand with a fresh token (it can take 1-2 hours); it repeats Sundays 11:00 IST. The daily job adds one real day every morning.

## What your Chartink scan really is
3 consecutive rising **5-minute** closes (bars opening 9:15, 9:20, 9:25 -> through 9:30), each bar's volume above its 15-bar average (which reaches back into yesterday's quiet afternoon, so it is weak at the open), market cap < 20,000 Cr. `replica_scan` rebuilds the price part for the whole market from the 09:20/09:25/09:30 snapshots plus volume vs the 6-day average. It is tracked beside the Chartink list (study only) and becomes the fallback list if Chartink's row hasn't appeared by 09:40. EOD fetches the late Chartink row for the record either way.

## Setup (once)
1. New GitHub repo, push this folder.
2. Secrets: `UPSTOX_ACCESS_TOKEN`, `CHARTINK_URL`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
3. Actions → `radar-morning` → Run workflow → mode **check**. Read the Telegram self-test. Fix anything marked FAIL before trusting a morning run.
4. **Upstox token**: normal access tokens expire every day (~3:30 AM). This is the only non-automatic part. Use Upstox's long-validity read-only (extended) token if your app offers it — verify on your Upstox developer app page — otherwise refresh the secret each morning. A dead token sends a Telegram message and stops.

## Files
`radar/main.py` flow · `upstox.py` API · `chartink.py` 9:25 row · `universe.py` breadth/sectors/bhavcopy · `events.py` news & NSE filings · `features.py` · `scoring.py` gates+score (edit `config.py`) · `review.py` EOD lift analysis · `tests/` offline simulation (`pytest`).

## Data recorded per day (`data/YYYY-MM-DD/`)
`universe_0925/0945/1030/eod.csv.gz` · `indices_0925.csv` · `breadth.csv` · `sectors_*.csv` · `chartink_list.json` (+ `chartink_raw_bucket.json`, dropped/unmatched names) · `features_0925.csv` (every feature, gate result, reject reason, score parts) · `events_raw.json` · `watch_ticks.csv` (per-minute depth/volume spike) · `candles/*.csv` · `outcomes.csv` · `market_movers_15pct.csv` · `feature_lift.csv`. Rolling dataset: `data/master_features.csv`.

## Honest limits
- Gates/weights in `config.py` are priors from 2 days of data. Nothing is validated. `feature_lift` stays silent until 5 winners exist.
- Untested against live endpoints (no network in the build environment): Upstox response fields, Chartink parsing of the full list, NSE announcement endpoints, NSE bhavcopy/sector CSV URLs. `--mode check` reports each one.
- `ohlc.close` vs `net_change` meaning of previous close is verified by the self-test output (both are printed).
- Chartink's last backtest row of a day is 15:25, so candles look START-labelled: the 9:25 row is the 9:25-9:30 candle and can't exist before 9:30. `REF_TIME` is 09:30 on that basis; `--mode check` re-reports the labels. All 1-min candles are saved so any other reference can be re-evaluated.
- Circuit limits come from the latest close, so after-hours `band` readings look odd (23.7% for a 20% stock); bands are snapped to 2/5/10/20 and, when available, overridden by NSE's own price band.
- Sector map covers ~750 stocks; the rest use NSE's industry field (no sector rank for those).
