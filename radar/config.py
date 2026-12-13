"""All tunable settings in one place. Times are IST."""
from datetime import timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))

# ---- schedule ---------------------------------------------------------------
REF_TIME = "09:30"                  # Chartink labels 5-min candles by START time: the "9:25 am" row = 09:25-09:30 candle, known only at 09:30
OPEN_TIME = "09:15"
SNAP_TIMES = ["09:20:10", "09:25:10", "09:30:10", "09:45:00", "10:30:00"]   # 09:20/25/30 = the three 5-min bar closes of the scan; 09:30:10 = reference state
CHARTINK_POLL_START = "09:29:30"    # row cannot exist before 09:30; free plan adds a little delay
CHARTINK_POLL_EVERY = 30            # seconds
CHARTINK_DEADLINE = "10:30:00"      # keep polling the BACKTEST row until then; the live page is never used
REPLICA_FALLBACK_PICK = False       # True = if the backtest row is late, pick from our own scan after CHARTINK_FALLBACK_AFTER
CHARTINK_FALLBACK_AFTER = "09:40:00"
REPLICA_MIN_VOL = 0.2               # own-scan: volume so far / 6-day avg daily volume
REPLICA_EXTRA_N = 20                # extra own-scan names tracked beside the Chartink list (study only, not pick-eligible)
REPLICA_FALLBACK_N = 40
TRACK_UNTIL = "10:45:00"            # per-minute order-book recording stops here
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

TARGET_PCT = 5.0              # alert-only levels for the pick
STOP_PCT = -2.5

UC_ALERTS_ENABLED = False     # a lock-at-UC alert is after the fact (nobody can buy a locked stock); still recorded in watch_ticks.csv for the review
UC_ALERT_MIN_BAND = 20.0      # "UC LOCKED" Telegram alerts only for stocks that CAN reach 15-20% (5%/10%-band UCs are noise)
SCHEDULE_LATE_LIMIT = "09:22:00"   # a scheduled run that starts later than this is skipped (its 09:20/09:25 snapshots would be wrong)
LATE_SNAP_TOLERANCE = 90      # seconds
