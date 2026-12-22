"""Trade Desk settings: the one place to edit limits. Dollar amounts are strings
so they stay exact (Decimal), never floats."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/New_York")
TRACKING_START = datetime(2026, 8, 26, tzinfo=TZ)

# When tickets went live. Fills opened before this can't have had a ticket, so they
# are labeled after the fact (see trade_desk.label_position). None: not live yet.
TICKETS_LIVE_FROM: datetime | None = datetime(2026, 12, 23, tzinfo=TZ)
HISTORIC_GAMBLE_OVER = Decimal("10")    # those labels: a stake above this is a gamble

BANKROLL = Decimal("950")
STAKE = Decimal("3")            # most a trade may cost, fees included
MAX_PER_GAME = Decimal("6")     # open positions + resting tickets + the new ticket
GAMBLE_BUCKET = Decimal("50")   # per season, never refilled by winnings
MIN_EDGE = Decimal("0.04")      # dollars per contract, after fees

# Performance page
SMALL_SAMPLE = 100              # "small sample" tag below this many bets
TARGET_BETS = 420
TARGET_IR = 2.0
STEP_UPS = ((150, Decimal("5")), (300, Decimal("10")))  # (new trades needed, stake)

# Kalshi's published fee formula: rate * multiplier * C * P * (1 - P).
# https://kalshi.com/docs/kalshi-fee-schedule.pdf ; rounding per
# https://docs.kalshi.com/getting_started/fee_rounding (direct members: $0.0001).
# Which structure and multiplier a market uses is read live from its series
# (fee_type, fee_multiplier), never assumed here. Checked against real fills 2026-12-22.
TAKER_RATE = Decimal("0.07")
MAKER_SHARE = {                 # maker fee as a share of the taker fee, by fee_type
    "quadratic": Decimal("0"),
    "quadratic_with_maker_fees": Decimal("0.25"),
    "quadratic_with_combo_maker_fees": Decimal("0.5"),
}
BALANCE_PRECISION = Decimal("0.0001")
