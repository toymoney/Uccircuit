"""All tunable settings in one place. Times are IST."""
from datetime import timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))

# ---- schedule ---------------------------------------------------------------
REF_TIME = "09:30"                  # Chartink labels 5-min candles by START time: the "9:25 am" row = 09:25-09:30 candle, known only at 09:30
OPEN_TIME = "09:15"
SNAP_TIMES = ["09:20:10", "09:25:10", "09:30:10", "09:45:00", "10:30:00",
              "11:00:00", "11:30:00", "12:00:00", "12:30:00", "13:00:00", "13:30:00", "14:00:00", "14:30:00", "15:00:00", "15:15:00"]   # 09:20/25/30 = the three 5-min bar closes of the scan; 09:30:10 = reference state
CHARTINK_POLL_START = "09:29:30"    # row cannot exist before 09:30; free plan adds a little delay
CHARTINK_POLL_EVERY = 30            # seconds
CHARTINK_DEADLINE = "10:30:00"      # keep polling the BACKTEST row until then; the live page is never used
REPLICA_FALLBACK_PICK = False       # True = if the backtest row is late, pick from our own scan after CHARTINK_FALLBACK_AFTER
CHARTINK_FALLBACK_AFTER = "09:40:00"
REPLICA_MIN_VOL = 0.2               # own-scan: volume so far / 6-day avg daily volume
REPLICA_EXTRA_N = 20                # extra own-scan names tracked beside the Chartink list (study only, not pick-eligible)
REPLICA_FALLBACK_N = 40
TRACK_UNTIL = "15:30:00"            # per-minute order-book recording stops here (market close)
TICK_EVERY = 60                     # seconds
EOD_AFTER = "15:40:00"

# ---- hard gates (a stock must pass ALL to be a candidate) -------------------
# Starting values taken from only 2 clean days (9-10 Dec 2026). They are priors, not proof.
GATES = dict(
    min_price=20.0,
    min_band_pct=20.0,        # only a 20% price band can reach +15-20%
    min_gain=4.0,             # % vs previous close at 9:25
    max_gain=12.0,            # already too extended above this
    max_gap=3.0,              # big gap-ups were blow-offs (KOLTEPATIL)
    max_vol_ratio=8.0,        # first-10-min volume / 20d avg daily volume; huge = climax
    min_turnover_cr=0.4,      # must be tradeable
    min_room_to_uc=8.0,       # % left to the upper circuit
    min_ltp_vs_atp=0.0,       # price above day's average traded price
    max_chase_since_ref=3.0,  # % already moved since 9:25 when the list arrives
)
MIN_SCORE = 30.0              # below this the answer is NO TRADE

# soft score weights (max points per component)
W = dict(vol=20, spike=10, clv=10, atp=8, bidask=8, base=12, breakout=12,
         vdu=6, contraction=4, sector=6, catalyst=10, delivery=4, accel=4)

TARGET_PCT = 20.0             # pick target: % vs previous close (20 = upper circuit of a 20% band); alert-only
STOP_PCT = -2.5

UC_ALERTS_ENABLED = False     # a lock-at-UC alert is after the fact (nobody can buy a locked stock); still recorded in watch_ticks.csv for the review
UC_ALERT_MIN_BAND = 20.0      # "UC LOCKED" Telegram alerts only for stocks that CAN reach 15-20% (5%/10%-band UCs are noise)
SCHEDULE_LATE_LIMIT = "09:22:00"   # a scheduled run that starts later than this is skipped (its 09:20/09:25 snapshots would be wrong)
LATE_SNAP_TOLERANCE = 90      # seconds

# ---- all-day tracking + live alerts ---------------------------------------------
ALERT_UNTIL = "15:15:00"          # no new alerts after this (nobody can act near the close)
ALERT_SURGE_PCT = 3.0             # list stock up this % within ALERT_SURGE_WINDOW_MIN minutes -> SURGE alert
ALERT_SURGE_WINDOW_MIN = 5
ALERT_MIN_BAND = 10.0             # ignore 5%-band stocks for surge / volume alerts
ALERT_VOL_X = 10.0                # last-minute volume as a multiple of the stock's average minute -> VOLUME BURST (with price up)
SWEEP_EVERY = 180                 # seconds between whole-market checks for NEW movers not on the 9:25 list
SWEEP_MIN_CHG = 5.0               # new mover must be at least this % up
SWEEP_RISE_PTS = 3.0              # ...or jumped by this many points since the previous sweep
SWEEP_MIN_TURNOVER_CR = 1.0
SWEEP_MAX_PER_RUN = 6             # max new-mover alerts per sweep
GIT_SYNC_EVERY = 1800             # seconds: save recorded data to the repo during the day
HANDOFF_AFTER_MIN = 335           # GitHub stops a job at 6 h: before that, start a fresh job that continues the tracking

# ---- own 9:25 scan (replaces Chartink) + short messages ---------------------------
SCAN_TOL = 0.003                  # snapshot pre-filter tolerance (snapshots are taken ~10 s after the bar close)
SCAN_LATE_MIN_CHG = 1.0           # late start only: verify stocks that are at least this % up now
SCAN_LATE_MAX_CAND = 600
SCAN_MAX_WATCH = 80               # stocks tracked all day, strongest first
SEND_NO_TRADE = True              # True: send "NO TRADE" when no stock passes; False: stay silent
EOD_WATCH_N = 10                  # next-day watchlist size
EOD_MIN_PRICE = 20.0
EOD_MIN_TURNOVER_CR = 2.0
EOD_MIN_CHG = 8.0                 # strong closer: at least this % up for the day ...
EOD_NEAR_HIGH_PCT = 2.0           # ... and closing within this % of the day's high (stocks closing AT upper circuit always qualify)

# BUY-signal conditions (alerts send ONLY 'BUY <SYMBOL> for UC'; nothing informational)
ALERT_MAX_PER_DAY = 4             # at most this many BUY signals a day from the live tracker (the 9:30 pick is separate) ...
ALERT_MAX_BEFORE_10 = 2           # ... of which at most this many before ALERT_SPLIT_TIME, so the rest stay free for later movers
ALERT_SPLIT_TIME = "10:00:00"
ALERT_MIN_CHG = 3.0               # day gain must be within [ALERT_MIN_CHG, ALERT_MAX_CHG] % (not flat, not already extended)
ALERT_MAX_CHG = 12.0
ALERT_MIN_ROOM = 8.0              # at least this many % still left to the upper circuit
ALERT_MIN_TURNOVER_CR = 2.0
