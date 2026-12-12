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

## Do I run anything by hand?
No. `radar-morning` (09:05 IST) and `radar-eod` (15:50 IST) are scheduled Mon-Fri. The only daily manual step is the Upstox token (below), unless you have a long-validity one. GitHub sometimes delays or drops scheduled runs, so there are backup crons at 09:12 and 09:18 (a marker file stops duplicates; a scheduled run starting after 09:22 is skipped with a Telegram note). Manual runs after 09:30 still work for testing, but every snapshot row carries `late_sec` and the own scan is skipped when snapshots are more than 90 s late.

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
