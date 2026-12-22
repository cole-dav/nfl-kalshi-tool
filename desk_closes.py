"""
Closing prices for the Trade Desk: each market's last bid/ask before kickoff.

Kickoff is the nflverse schedule's time (a Kalshi market's close_time is not the
kickoff). The quote comes from Kalshi's public 1-minute candlesticks, which record
the real bid and ask. A minute is only skipped when nothing changed, so the last
candle ending at or before kickoff holds the quote that stood at kickoff.

Nothing is ever filled in: with no two-sided quote before kickoff, the close is
stored as missing. A failed request stores nothing and is retried.
"""

from __future__ import annotations

import os
import threading
import time
import traceback
from datetime import datetime, timedelta
from decimal import Decimal

import desk_calc as dc
import desk_config as cfg
import trade_desk as desk
from kalshi_book import public_get

LOOKBACK = (2 * 3600, 24 * 3600)    # seconds before kickoff to search; the wider only if the first is empty
SETTLE = 10 * 60            # wait this long after kickoff before reading it
PACE = 1.0                  # seconds between Kalshi requests
MAX_REFUSED = 5
POLL = 15 * 60
wake = threading.Event()    # set after an import


def _status(e: Exception) -> int | None:
    return getattr(getattr(e, "response", None), "status_code", None)


class Kickoffs:
    """Kickoff times by game, from the nflverse schedule."""

    def __init__(self):
        self._seasons: dict[int, dict] = {}

    def _season(self, season: int) -> dict:
        if season not in self._seasons:
            import nflverse_data as nd
            out: dict[frozenset, list[datetime]] = {}
            for r in nd.load_schedules(season).to_dict("records"):
                if isinstance(r.get("gametime"), str) and isinstance(r.get("gameday"), str):
                    teams = frozenset(nd.nflverse_to_kalshi_team(r[k]) for k in ("away_team", "home_team"))
                    out.setdefault(teams, []).append(
                        datetime.fromisoformat(f"{r['gameday']}T{r['gametime']}").replace(tzinfo=cfg.TZ))
            self._seasons[season] = out
        return self._seasons[season]

    def get(self, m: dc.Market) -> datetime | None:
        """The two teams' meeting nearest the ticker's date, within three days in case
        the game was moved after the market was listed."""
        day = m.date
        if day is None:
            return None
        noon = datetime(day.year, day.month, day.day, 12, tzinfo=cfg.TZ)
        near = [k for k in self._season(dc.season_of(noon)).get(frozenset(m.teams or ()), [])
                if abs(k.date() - day) <= timedelta(days=3)]
        return min(near, key=lambda k: abs(k - noon)) if near else None


def _candles(ticker: str, start: int, end: int, archived: bool) -> list[dict]:
    """1-minute candles, from the live or archive endpoint, whichever has the market."""
    paths = [f"/series/{ticker.split('-')[0]}/markets/{ticker}/candlesticks", f"/historical/markets/{ticker}/candlesticks"]
    for i, path in enumerate(reversed(paths) if archived else paths):
        if i:
            time.sleep(PACE)
        try:
            return public_get("/trade-api/v2" + path, {"start_ts": start, "end_ts": end, "period_interval": 1})["candlesticks"]
        except Exception as e:
            if _status(e) != 404 or i:
                raise
    return []


def closing_quote(ticker: str, kickoff: datetime, archived: bool = False) -> tuple[Decimal, Decimal, int] | None:
    """(YES bid, YES ask, time of the candle) at kickoff, or None if there was no
    two-sided quote."""
    end = int(kickoff.timestamp())
    before = []
    for i, span in enumerate(LOOKBACK):
        if i:
            time.sleep(PACE)
        before = [c for c in _candles(ticker, end - span, end, archived) if c["end_period_ts"] <= end]
        if before:
            break
    if not before:
        return None
    last = max(before, key=lambda c: c["end_period_ts"])
    close = lambda side: last[side].get("close_dollars", last[side].get("close"))
    if close("yes_bid") is None or close("yes_ask") is None:
        return None
    bid, ask = Decimal(close("yes_bid")), Decimal(close("yes_ask"))
    return (bid, ask, last["end_period_ts"]) if 0 < bid < ask < 1 else None     # 0 or 1: that side was empty


def update(now: datetime | None = None) -> tuple[int, int]:
    """Fetch every closing quote that's due. Returns (stored, still to do)."""
    if not os.path.exists(desk.DB_PATH):
        return 0, 0
    now, kickoffs = now or datetime.now(cfg.TZ), Kickoffs()
    with desk._db() as con:
        lots = desk.pnl_lots(con)[0]
        have = dict(con.execute("SELECT ticker, kickoff FROM closes"))
    due = []
    for ticker in sorted({l.ticker for l in lots if l.opened >= cfg.TRACKING_START}):
        m = dc.parse_market(ticker)
        if not (m.nfl and m.game):
            continue
        k = kickoffs.get(m)
        # A changed kickoff means the game was moved after its close was read.
        if k and k + timedelta(seconds=SETTLE) <= now and have.get(ticker) != k.isoformat():
            due.append((k, ticker))
    if not due:
        return 0, 0
    cutoff = datetime.fromisoformat(public_get("/trade-api/v2/historical/cutoff")["market_settled_ts"].replace("Z", "+00:00"))
    n = refused = 0             # refused: rate-limited lookups in a row
    for k, ticker in sorted(due, reverse=True):
        time.sleep(PACE)
        try:
            q = closing_quote(ticker, k, archived=k < cutoff)
        except Exception as e:
            if _status(e) == 404:
                q = None
            elif _status(e) == 429:
                refused += 1
                if refused == MAX_REFUSED:
                    break       # the next pass continues
                time.sleep(3 * PACE)
                continue
            else:
                print(f"trade desk: closing price request failed ({type(e).__name__})", flush=True)
                continue
        with desk._db(write=True) as con:
            con.execute("INSERT OR REPLACE INTO closes VALUES (?, ?, ?, ?, ?)",
                        (ticker, k.isoformat(), *((str(q[0]), str(q[1]), q[2]) if q else (None, None, None))))
        n, refused = n + 1, 0
    return n, len(due) - n


def loop() -> None:
    """Background thread for the server."""
    time.sleep(20)
    while True:
        wake.clear()
        left = 0
        try:
            _, left = update()
        except Exception as e:
            if _status(e) is None:
                traceback.print_exc()
        wake.wait(2 * 60 if left else POLL)
