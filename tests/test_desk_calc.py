"""Trade Desk math and rules. Synthetic data only: the real P&L export is private
and never belongs in the repo."""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from decimal import Decimal as D
from itertools import permutations

import pytest

import desk_calc as dc
import desk_config as cfg

PLAIN = dc.FeeModel("quadratic")                       # props: makers pay nothing
MAKER = dc.FeeModel("quadratic_with_maker_fees")       # moneyline, spread, total
ML = "KXNFLGAME-26DEC24HOUPHI-PHI"


@pytest.fixture(autouse=True)
def default_limits(monkeypatch):
    """Editing the live config must not break the math tests."""
    for k, v in dict(STAKE="3", MAX_PER_GAME="6", GAMBLE_BUCKET="50", MIN_EDGE="0.04").items():
        monkeypatch.setattr(cfg, k, D(v))


# -- fees --

@pytest.mark.parametrize("fees,price,n,taker,want", [
    (PLAIN, "0.50", 1, True, "0.0175"),
    (PLAIN, "0.62", 2, True, "0.0330"),     # 0.032984 rounds up to the next $0.0001
    (PLAIN, "0.50", 5, False, "0"),
    (MAKER, "0.50", 1, False, "0.0044"),    # 0.004375
    (MAKER, "0.50", 5, True, "0.0875"),
    (dc.FeeModel("quadratic_with_combo_maker_fees"), "0.50", 1, False, "0.0088"),
    (dc.FeeModel("quadratic", D("0.5")), "0.50", 1, True, "0.0088"),
])
def test_order_fee(fees, price, n, taker, want):
    assert fees.order_fee(price, n, taker) == D(want)


def test_fee_rounds_the_whole_debit_for_fractional_contracts():
    # Kalshi rounds the balance change, not the fee alone: 0.063 + 0.0040131 -> 0.0671
    fee = PLAIN.order_fee("0.09", "0.7", True)
    assert D("0.063") + fee == D("0.0671")


def test_fee_is_symmetric_and_rounded_once_per_order():
    assert PLAIN.order_fee("0.30", 1, True) == PLAIN.order_fee("0.70", 1, True)
    assert PLAIN.order_fee("0.35", 8, True) < 8 * PLAIN.order_fee("0.35", 1, True)


def test_unknown_fee_type_raises_instead_of_guessing():
    with pytest.raises(dc.UnknownFee):
        dc.FeeModel("flat").order_fee("0.50", 1, True)


# -- edge --

def test_edge_resting_and_crossing():
    rest = dc.quote("0.60", "0.50", MAKER, ask="0.52")
    assert not rest.taker
    assert rest.edge == D("0.60") - D("0.50") - rest.fee / rest.contracts
    cross = dc.quote("0.60", "0.52", MAKER, ask="0.52")
    assert cross.taker
    assert cross.fee_per_contract > rest.fee_per_contract


def test_edge_with_an_empty_ask_side_is_resting():
    assert not dc.quote("0.60", "0.99", PLAIN, ask=None).taker


def test_max_limit_is_the_last_tick_that_clears():
    q = dc.max_limit("0.60", PLAIN)
    assert q.price == D("0.56") and q.edge == D("0.04")     # exactly 4c passes
    assert not dc.quote("0.60", "0.57", PLAIN).clears
    # A maker fee costs one more tick.
    assert dc.max_limit("0.60", MAKER).price == D("0.55")


def test_max_limit_across_the_spread():
    # 0.54 + 1.7c taker fee clears 4c; 0.55 doesn't. Resting stops below the ask.
    assert dc.max_limit("0.60", PLAIN, ask="0.50").price == D("0.54")
    assert dc.max_limit("0.60", PLAIN, ask="0.50", resting_only=True).price == D("0.49")
    assert dc.max_limit("0.04", PLAIN) is None


def test_price_ticks():
    assert dc.price_ticks(None) == dc.price_ticks([{"start": "0", "end": "1", "step": "0.01"}])
    sub = dc.price_ticks([{"start": "0", "end": "0.1", "step": "0.001"}, {"start": "0.1", "end": "1", "step": "0.01"}])
    assert D("0.001") in sub and D("0.11") in sub and D("0.111") not in sub


# -- contract count --

@pytest.mark.parametrize("price,taker,want", [
    ("0.50", True, 5),      # 6 x 0.50 = $3.00 leaves nothing for the fee
    ("0.50", False, 6),     # no maker fee: exactly $3.00 fits
    ("0.99", True, 3),
    ("0.01", True, 280),
])
def test_max_contracts(price, taker, want):
    assert dc.max_contracts(price, PLAIN, taker) == want


def test_max_contracts_is_the_most_that_fits():
    for fees in (PLAIN, MAKER):
        for taker in (True, False):
            for p in dc.cent_ticks():
                n = dc.max_contracts(p, fees, taker)
                assert n >= 1
                assert p * n + fees.order_fee(p, n, taker) <= cfg.STAKE
                assert p * (n + 1) + fees.order_fee(p, n + 1, taker) > cfg.STAKE


# -- tickers --

def test_every_matchup_splits_one_way():
    codes = dc.TEAMS - {"LA", "JAX", "WSH"}
    for a, b in permutations(codes, 2):
        assert dc._split_teams(a + b) == (a, b), a + b
    assert dc._split_teams("LACAR") == ("LAR", "CAR")


@pytest.mark.parametrize("ticker,nfl,parlay,kind", [
    ("KXNFLGAME-26DEC24HOUPHI-PHI", True, False, "Moneyline"),
    ("KXSB-28-KC", True, False, "Futures"),
    ("KXRECORDNFLBEST-28-KC", True, False, "Futures"),
    ("KXNFLRACE-26DEC24HOUPHI-10-HOU", True, False, "Other game market"),
    ("KXMVENFLSINGLEGAME-S2026ABC-DEF", False, True, "Parlay"),
    ("KXNBAGAME-26DEC25NYKBOS-BOS", False, False, "Non-NFL"),
])
def test_parse_market(ticker, nfl, parlay, kind):
    m = dc.parse_market(ticker)
    assert (m.nfl, m.parlay, m.market_type) == (nfl, parlay, kind)


@pytest.mark.parametrize("ticker,side,team", [
    ("KXNFLGAME-26DEC24HOUPHI-PHI", "yes", "PHI"),
    ("KXNFLGAME-26DEC24HOUPHI-PHI", "no", "HOU"),
    ("KXNFLSPREAD-26DEC24HOUPHI-HOU7", "yes", "HOU"),
    ("KXNFL1HSPREAD-26DEC24HOUPHI-HOU14", "no", "PHI"),
    ("KXNFLSPREAD-28JAN08LACAR-LA4", "yes", "LAR"),
    ("KXNFLTOTAL-26DEC24HOUPHI-45", "yes", None),
    ("KXNFLTEAMTOTAL-26DEC24HOUPHI-PHI21", "yes", None),
])
def test_direction(ticker, side, team):
    assert dc.direction(dc.parse_market(ticker), side) == team


# -- rules --

def rules(ticker, side="yes", held=(), prob="0.60", price="0.50", **kw):
    return {b.rule: b for b in dc.check_trade(ticker, side, dc.quote(prob, price, PLAIN, **kw), held)}


def test_clean_trade_passes():
    assert rules(ML) == {}


def test_edge_and_stake_blocks():
    assert set(rules(ML, prob="0.53")) == {"edge"}
    assert set(rules(ML, contracts=7)) == {"stake"}


def test_game_cap_counts_positions_and_resting_tickets():
    held = [dc.Exposure("KXNFLTOTAL-26DEC24HOUPHI-45", "yes", D("1.50")),
            dc.Exposure("KXNFLREC-26DEC24HOUPHI-HOUNCOLLINS12-6", "yes", D("1.50"), resting=True)]
    assert rules(ML, held=held) == {}                           # 1.50 + 1.50 + 3.00 = exactly $6
    held.append(dc.Exposure("KXNFLTOTAL-26DEC24HOUPHI-50", "no", D("0.01")))
    b = rules(ML, held=held)
    assert set(b) == {"game_cap"} and len(b["game_cap"].related) == 3
    assert rules("KXNFLGAME-26DEC27GBCHI-GB", held=held) == {}  # another game


@pytest.mark.parametrize("ticker,side,blocked", [
    ("KXNFLSPREAD-26DEC24HOUPHI-PHI7", "yes", True),    # alternate spread
    ("KXNFLSPREAD-26DEC24HOUPHI-HOU3", "no", True),     # PHI +3
    ("KXNFLGAME-26DEC24HOUPHI-HOU", "no", True),        # the other moneyline market
    ("KXNFL1HSPREAD-26DEC24HOUPHI-PHI4", "yes", True),
    ("KXNFLGAME-26DEC24HOUPHI-HOU", "yes", False),      # other direction
    ("KXNFLTOTAL-26DEC24HOUPHI-45", "yes", False),
    ("KXNFLGAME-26DEC27PHIDAL-PHI", "yes", False),      # same team, another game
])
def test_same_team_block(ticker, side, blocked):
    held = [dc.Exposure(ML, "yes", D("1"))]
    b = rules(ticker, side, held)
    assert ("same_team" in b) == blocked
    if blocked:
        assert b["same_team"].related == tuple(held)


@pytest.mark.parametrize("ticker,rule", [
    ("KXNFLTD-26DEC24HOUPHI-HOUNCOLLINS12-2", "td_market"),
    ("KXNFLTD-26DEC24HOUPHI-HOUNCOLLINS12-1", None),
    ("KXNFL2TD-26DEC24HOUPHI-HOUNCOLLINS12", "td_market"),
    ("KXNFLFIRSTTD-26DEC24HOUPHI-HOUNCOLLINS12", "td_market"),
    ("KXNFLTEAMFIRSTTD-26DEC24HOUPHI-HOU-NCOLLINS12", "td_market"),
    ("KXNFLFIRSTTDTEAM-26DEC24HOUPHI-HOU", "td_market"),
    ("KXNFLPASSTDS-26DEC24HOUPHI-HOUCSTROUD7-2", None),
    ("KXNBAGAME-26DEC25NYKBOS-BOS", "non_nfl"),
    ("KXMVECROSSCATEGORY-S2026ABC-DEF", "parlay"),
])
def test_market_blocks(ticker, rule):
    assert set(rules(ticker)) == ({rule} if rule else set())


def test_gamble_bucket():
    assert dc.check_gamble("5", "45") == []
    assert "only $5.00 is left" in dc.check_gamble("5.01", "45")[0].why
    assert "empty" in dc.check_gamble("0.01", "50")[0].why


# -- positions and performance --

T0 = datetime(2026, 9, 10, 12, tzinfo=cfg.TZ)


def lot(ticker, net, price="0.50", n="2", side="yes", fees="0", days=0):
    return dc.Lot(ticker, side, D(n), D(price), D(fees), D(net), T0 + timedelta(days=days), T0 + timedelta(days=days + 1))


def test_positions_group_by_ticker_and_side():
    ps = dc.group_positions([lot("A", "1", days=3), lot("A", "-0.5", price="0.25"), lot("A", "1", side="no")])
    assert len(ps) == 2
    a = next(p for p in ps if p.side == "yes")
    assert (a.contracts, a.stake, a.net) == (D(4), D("1.5"), D("0.5"))
    assert a.opened == T0       # first open decides the date filter


def test_performance_and_ir():
    ps = dc.group_positions([lot("A", "1"), lot("B", "-1"), lot("C", "1"), lot("D", "0", fees="0.02")])
    s = dc.performance(ps)
    assert (s["wins"], s["losses"], s["pushes"]) == (2, 1, 1)
    assert s["staked"] == D(4) and s["net"] == D(1) and s["fees"] == D("0.02")
    # r = [1, -1, 1, 0]: mean 1/4, sample stdev sqrt(11/12)
    sd = math.sqrt(11 / 12)
    assert s["equal_roi"] == pytest.approx(0.25)
    assert s["ic"] == pytest.approx(0.25 / sd)
    assert s["ir"] == pytest.approx(0.25 / sd * 2)
    assert s["equal_roi_margin"] == pytest.approx(1.96 * sd / 2)


def test_dollar_ir_shows_sizing_damage():
    even = [lot(t, x) for t, x in zip("ABC", ("1", "1", "-1"))]
    s = dc.performance(dc.group_positions(even))
    assert s["ir"] == pytest.approx(s["ir_dollars"])        # same stake: same answer
    s = dc.performance(dc.group_positions(even[:2] + [lot("C", "-20", n="40")]))
    assert s["ir"] > 0 > s["ir_dollars"]


def test_ir_undefined():
    assert dc.information_ratio([0.5]) == (None, None)
    assert dc.information_ratio([0.1, 0.1, 0.1]) == (None, None)
    assert dc.performance([])["ir"] is None


def test_ir_by_season_splits_in_march():
    assert dc.season_of(datetime(2027, 1, 10, tzinfo=cfg.TZ)) == 2026
    assert dc.season_of(datetime(2027, 9, 10, tzinfo=cfg.TZ)) == 2027
    ps = dc.group_positions([lot("A", "1"), lot("B", "-0.5"), lot("C", "1", days=365)])
    assert set(dc.ir_by_season(ps)) == {2026, 2027}
