"""Closing prices on a faked Kalshi and schedule."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal as D

import pandas as pd
import pytest

import desk_calc as dc
import desk_closes as cl
import desk_config as cfg
import trade_desk as td

KICK = datetime(2026, 12, 24, 20, 15, tzinfo=cfg.TZ)
T0 = int(KICK.timestamp())
ML = "KXNFLGAME-26DEC24HOUPHI-PHI"


class Http(Exception):
    def __init__(self, code):
        self.response = type("R", (), {"status_code": code})()


def candle(offset, bid, ask, archive=False):
    k = "close" if archive else "close_dollars"
    return {"end_period_ts": T0 + offset, "yes_bid": {k: bid}, "yes_ask": {k: ask}}


@pytest.fixture(autouse=True)
def kalshi(tmp_path, monkeypatch):
    state = {"live": [candle(-60, "0.50", "0.52")], "archive": 404, "calls": [], "gametime": "20:15", "gameday": "2026-12-24"}

    def get(path, params=None):
        state["calls"].append(path)
        if path.endswith("/cutoff"):
            return {"market_settled_ts": "2026-11-02T00:00:00Z"}
        got = state["archive" if "/historical/" in path else "live"]
        if isinstance(got, int):
            raise Http(got)
        return {"candlesticks": got}

    monkeypatch.setattr(td, "DB_PATH", str(tmp_path / "desk.sqlite3"))
    monkeypatch.setattr(cl, "public_get", get)
    monkeypatch.setattr(cl, "PACE", 0)
    monkeypatch.setattr("nflverse_data.load_schedules", lambda s: pd.DataFrame([
        {"gameday": state["gameday"], "gametime": state["gametime"], "away_team": "HOU", "home_team": "PHI"},
        {"gameday": "2026-12-27", "gametime": "13:00", "away_team": "JAX", "home_team": "LA"},
        {"gameday": "2026-12-27", "gametime": None, "away_team": "GB", "home_team": "CHI"}]))
    return state


def bet(*rows):
    body = ["subtrader_id," + ",".join(td.COLUMNS)]
    for ticker, side, entry, opened in rows:
        body.append(f"x,trade,2,{ticker},{side},{entry},1,0.01,0,1,0.99,2026-12-25T01:00:00-05:00,{opened.isoformat()}")
    td.import_export("\n".join(body).encode())


def quote():
    return cl.closing_quote(ML, KICK)


def test_last_quote_at_or_before_kickoff(kalshi):
    kalshi["live"] = [candle(-3600, "0.40", "0.42"), candle(60, "0.90", "0.92"), candle(0, "0.55", "0.56"), candle(-60, "0.50", "0.52")]
    assert quote() == (D("0.55"), D("0.56"), T0)
    kalshi["live"] = [candle(-3960, "0.40", "0.42"), candle(60, "0.90", "0.92")]    # quiet hour: the quote stood
    assert quote()[:2] == (D("0.40"), D("0.42"))


@pytest.mark.parametrize("candles", [
    [], [candle(60, "0.5", "0.6")], [candle(0, "0.0000", "0.60")], [candle(0, "0.60", "1.0000")], [candle(0, None, "0.60")],
    [candle(-60, "0.50", "0.52"), candle(0, "0.0000", "0.52")],     # the bid was gone at kickoff
])
def test_no_two_sided_quote_is_missing_not_estimated(kalshi, candles):
    kalshi["live"] = candles
    assert quote() is None


def test_archive_fallback_both_ways(kalshi):
    kalshi["live"], kalshi["archive"] = 404, [candle(0, "0.30", "0.32", archive=True)]
    assert quote()[0] == D("0.30")
    kalshi["live"], kalshi["archive"] = [candle(0, "0.31", "0.33")], 404
    assert cl.closing_quote(ML, KICK, archived=True)[0] == D("0.31")


def test_kickoff_lookup():
    k = cl.Kickoffs()
    assert k.get(dc.parse_market(ML)) == KICK
    assert k.get(dc.parse_market("KXNFLGAME-26DEC27JACLAR-LAR")).hour == 13      # nflverse calls them JAX and LA
    assert k.get(dc.parse_market("KXNFLGAME-26DEC27GBCHI-GB")) is None           # no time set
    assert k.get(dc.parse_market("KXNFLGAME-26OCT04HOUPHI-PHI")) is None
    assert k.get(dc.parse_market("KXSB-27-KC")) is None


def test_update_and_report(kalshi, monkeypatch):
    class Later(datetime):
        now = classmethod(lambda cls, tz=None: KICK + timedelta(days=2))
    monkeypatch.setattr(td, "datetime", Later)
    early, late = KICK - timedelta(days=1), KICK + timedelta(minutes=30)
    spread = "KXNFLSPREAD-26DEC24HOUPHI-PHI3"
    bet((ML, "yes", "0.45", early), (ML, "no", "0.50", early), (spread, "yes", "0.20", late), ("KXSB-27-KC", "yes", "0.1", early))
    assert cl.update(KICK + timedelta(minutes=5)) == (0, 0)          # too soon
    assert td.report()["closes_pending"] == 3
    assert cl.update(KICK + timedelta(hours=5)) == (2, 0)
    r = td.report()
    got = {(p["ticker"], p["side"]): (p["close"], p["in_game"]) for p in r["positions"]}
    assert got == {(ML, "yes"): (0.51, False), (ML, "no"): (0.49, False), (spread, "yes"): (None, True), ("KXSB-27-KC", "yes"): (None, False)}
    c = r["closing_line"]
    assert (c["with_close"], c["missing"], c["in_game"], c["beat_pct"], r["closes_pending"]) == (2, 1, 1, 0.5, 0)
    assert c["avg_cents"] == pytest.approx(2.5)
    kalshi["calls"].clear()
    assert cl.update(KICK + timedelta(hours=6)) == (0, 0) and not kalshi["calls"]


def test_failures_are_retried_but_a_real_absence_is_kept(kalshi):
    bet((ML, "yes", "0.45", KICK - timedelta(days=1)))
    later = KICK + timedelta(hours=5)
    for code in (429, 500):
        kalshi["live"] = code
        assert cl.update(later) == (0, 1) and td.report()["closing_line"]["missing"] == 1
    kalshi["live"] = 404
    assert cl.update(later) == (1, 0) and cl.update(later) == (0, 0)
    assert td.report()["closing_line"]["missing"] == 1


def test_moved_game_is_read_again(kalshi):
    bet((ML, "yes", "0.45", KICK - timedelta(days=1)))
    assert cl.update(KICK + timedelta(hours=5)) == (1, 0)
    kalshi["gameday"] = "2026-12-26"
    kalshi["live"] = [candle(2 * 86400, "0.60", "0.62")]
    assert cl.update(KICK + timedelta(days=3)) == (1, 0)
    assert td.report()["positions"][0]["close"] == 0.61


def test_one_refusal_does_not_stop_the_pass(kalshi, monkeypatch):
    others = [f"KXNFLSPREAD-26DEC24HOUPHI-PHI{i}" for i in range(3, 10)]
    bet(*((t, "yes", "0.45", KICK - timedelta(days=1)) for t in others))
    real, seen = cl.public_get, []

    def flaky(path, params=None):
        if "candlesticks" in path:
            seen.append(path)
            if len(seen) == 1:
                raise Http(429)
        return real(path, params)
    monkeypatch.setattr(cl, "public_get", flaky)
    assert cl.update(KICK + timedelta(hours=5)) == (6, 1)
    seen.clear()
    kalshi["live"] = 429
    assert cl.update(KICK + timedelta(hours=5)) == (0, 1)
