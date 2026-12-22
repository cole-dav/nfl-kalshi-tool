"""
Trade Desk calculations: fees, edge, sizing, rule checks and performance
statistics. Pure functions only -- no network, no storage, no clock.

Prices are dollars per contract for the side being bought (a NO at 35c is
Decimal("0.35")), and money is Decimal throughout; only the statistics are floats.
"""

from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Iterable, Sequence

import desk_config as cfg

ZERO, ONE = Decimal(0), Decimal(1)
CENT = Decimal("0.01")


def dec(v) -> Decimal:
    """Exact Decimal from a Kalshi fixed-point string (or int/Decimal/float repr)."""
    return v if isinstance(v, Decimal) else Decimal(str(v))


def _ceil(x: Decimal, step: Decimal) -> Decimal:
    return (x / step).to_integral_value(ROUND_CEILING) * step


# -- fees -----------------------------------------------------------------------------------

class UnknownFee(ValueError):
    """The series' fee structure isn't one we have a published formula for."""


@dataclass(frozen=True)
class FeeModel:
    """A series' live fee structure (Kalshi's fee_type and fee_multiplier)."""
    fee_type: str
    multiplier: Decimal = ONE

    def rate(self, taker: bool) -> Decimal:
        if self.fee_type not in cfg.MAKER_SHARE:
            raise UnknownFee(f"no published formula for Kalshi fee type {self.fee_type!r}")
        share = ONE if taker else cfg.MAKER_SHARE[self.fee_type]
        return cfg.TAKER_RATE * dec(self.multiplier) * share

    def order_fee(self, price, contracts, taker: bool) -> Decimal:
        """Total fee for buying `contracts` at `price`. The model fee rounds up to
        $0.000001, then the whole debit rounds up to the account's balance
        precision. Kalshi's accumulator makes an order filled in pieces converge
        to this single-fill cost."""
        price, contracts = dec(price), dec(contracts)
        fee = _ceil(self.rate(taker) * contracts * price * (ONE - price), Decimal("0.000001"))
        if not fee:
            return ZERO
        cost = price * contracts
        return _ceil(cost + fee, cfg.BALANCE_PRECISION) - cost


# -- edge and sizing --------------------------------------------------------------------------

def is_taker(price, ask) -> bool:
    """A buy at or above the side's best ask crosses the spread."""
    return ask is not None and dec(price) >= dec(ask)


def max_contracts(price, fees: FeeModel, taker: bool, budget=None) -> int:
    """Most whole contracts whose cost plus fees fits in `budget` (default: the stake)."""
    price, budget = dec(price), dec(cfg.STAKE if budget is None else budget)
    if not ZERO < price < ONE:
        raise ValueError("price must be between $0 and $1")
    n = int((budget / price).to_integral_value(ROUND_FLOOR))
    while n > 0 and price * n + fees.order_fee(price, n, taker) > budget:
        n -= 1
    return n


@dataclass(frozen=True)
class Quote:
    """One possible order, fully costed."""
    price: Decimal
    taker: bool
    contracts: int
    fee: Decimal            # whole order
    fee_per_contract: Decimal
    cost: Decimal           # contracts * price + fee
    edge: Decimal           # per contract, after fees

    @property
    def clears(self) -> bool:
        return self.contracts > 0 and self.edge >= cfg.MIN_EDGE


def quote(prob, price, fees: FeeModel, ask=None, budget=None, contracts: int | None = None) -> Quote:
    """edge = my probability - (limit price + fee per contract). `prob` is the
    probability that the side being bought wins. Sized to the budget unless
    `contracts` is given. A crossing order is costed as if it all takes."""
    prob, price = dec(prob), dec(price)
    if not ZERO <= prob <= ONE:
        raise ValueError("probability must be between 0 and 1")
    taker = is_taker(price, ask)
    n = max_contracts(price, fees, taker, budget) if contracts is None else contracts
    fee = fees.order_fee(price, n, taker)
    each = fee / n if n else fees.order_fee(price, 1, taker)
    return Quote(price, taker, n, fee, each, price * n + fee, prob - price - each)


def cent_ticks() -> list[Decimal]:
    return [CENT * i for i in range(1, 100)]


def price_ticks(price_ranges: Sequence[dict] | None) -> list[Decimal]:
    """Valid limit prices from a market's price_ranges ({start, end, step})."""
    if not price_ranges:
        return cent_ticks()
    out = set()
    for r in price_ranges:
        p, end, step = dec(r["start"]), dec(r["end"]), dec(r["step"])
        while p <= end:
            if ZERO < p < ONE:
                out.add(p.normalize())
            p += step
    return sorted(out)


def max_limit(prob, fees: FeeModel, ask=None, ticks: Sequence[Decimal] | None = None,
              resting_only: bool = False) -> Quote | None:
    """The highest limit price that still clears the minimum edge, or None. With
    resting_only, prices that would cross the spread are skipped (the default
    ticket price)."""
    for p in sorted(ticks or cent_ticks(), reverse=True):
        if resting_only and is_taker(p, ask):
            continue
        q = quote(prob, p, fees, ask)
        if q.clears:
            return q
    return None


# -- markets ----------------------------------------------------------------------------------

# Kalshi codes, plus the LA/JAX/WSH spellings seen in older or other tickers.
TEAMS = frozenset("ARI ATL BAL BUF CAR CHI CIN CLE DAL DEN DET GB HOU IND JAC JAX KC LA LAC LAR LV "
                  "MIA MIN NE NO NYG NYJ PHI PIT SEA SF TB TEN WAS WSH".split())
_ALIAS = {"LA": "LAR", "JAX": "JAC", "WSH": "WAS"}
_GAME_RE = re.compile(r"^(\d{2}[A-Z]{3}\d{2})(?:\d{4})?([A-Z]{4,6})$")
# NFL series whose ticker doesn't say so.
_OTHER_NFL_SERIES = frozenset({"KXSB"})
# Winner and spread markets, for the full game or a half/quarter: YES backs the named team.
_DIRECTIONAL_RE = re.compile(r"^KXNFL(?:GAME|SPREAD|(?:[12]H|[1-4]Q)(?:WINNER|SPREAD)?)$")
_FIRST_TD_RE = re.compile(r"^KXNFL(?:TEAM)?FIRSTTD(?:TEAM)?$")
_MULTI_TD_RE = re.compile(r"^KXNFL[2-9]\+?TD$")

MARKET_TYPES = {
    "KXNFLGAME": "Moneyline", "KXNFLSPREAD": "Spread", "KXNFLTOTAL": "Game total",
    "KXNFLTEAMTOTAL": "Team total", "KXNFLRECYDS": "Player prop", "KXNFLREC": "Player prop",
    "KXNFLRSHYDS": "Player prop", "KXNFLRSHATT": "Player prop", "KXNFLPASSYDS": "Player prop",
    "KXNFLPASSTDS": "Player prop", "KXNFLPASSCOMP": "Player prop", "KXNFLPASSATT": "Player prop",
    "KXNFLPASSINT": "Player prop", "KXNFLLONGREC": "Player prop", "KXNFLLONGRSH": "Player prop",
    "KXNFLFFPTS": "Player prop", "KXNFLMOSTRECYDS": "Player prop", "KXNFLSACK": "Player prop",
    "KXNFLTKL": "Player prop", "KXNFLINT": "Player prop",
}


def _team(code: str) -> str:
    return _ALIAS.get(code, code)


def _split_teams(s: str) -> tuple[str, str] | None:
    """'LACAR' -> ('LAR', 'CAR'): the one split where both halves are team codes."""
    pairs = [(s[:i], s[i:]) for i in (2, 3) if s[:i] in TEAMS and s[i:] in TEAMS]
    return (_team(pairs[0][0]), _team(pairs[0][1])) if len(pairs) == 1 else None


@dataclass(frozen=True)
class Market:
    ticker: str
    series: str
    nfl: bool
    parlay: bool
    draft: bool
    game: str | None                # '26DEC24HOUPHI'; None for futures and season markets
    teams: tuple[str, str] | None   # (away, home)
    team: str | None                # the team a winner/spread market names
    market_type: str
    td_reason: str | None           # why the touchdown rule blocks it

    @property
    def date(self) -> date | None:
        """The game date in the ticker."""
        try:
            return datetime.strptime((self.game or "")[:7].title(), "%y%b%d").date()
        except ValueError:
            return None


def parse_market(ticker: str) -> Market:
    parts = ticker.strip().upper().split("-")
    series = parts[0]
    parlay = series.startswith("KXMV")
    nfl = not parlay and ("NFL" in series or series in _OTHER_NFL_SERIES)
    draft = "DRAFT" in series
    game = teams = team = None
    m = _GAME_RE.match(parts[1]) if len(parts) > 1 else None
    if nfl and m:
        teams = _split_teams(m.group(2))
        game = parts[1] if teams else None
    if teams and _DIRECTIONAL_RE.match(series) and len(parts) > 2:
        code = _team(re.sub(r"[\d.]+$", "", parts[-1]))
        team = code if code in teams else None

    td = None
    if _FIRST_TD_RE.match(series):
        td = "first-TD and team first-TD markets"
    elif _MULTI_TD_RE.match(series):
        td = "2+ TD markets"
    elif series == "KXNFLTD" and re.fullmatch(r"[\d.]+", parts[-1]) and Decimal(parts[-1]) > 1:
        td = "2+ TD markets"        # KXNFLTD also lists each player's 2+ and 3+ lines

    if parlay:
        kind = "Parlay"
    elif not nfl:
        kind = "Non-NFL"
    elif series == "KXNFLTD" or td:
        kind = "2+ TD" if td and td.startswith("2+") else "First TD" if td else "Anytime TD"
    elif series in MARKET_TYPES:
        kind = MARKET_TYPES[series]
    else:
        kind = "Other game market" if game else "Futures"
    return Market(ticker, series, nfl, parlay, draft, game, teams, team, kind, td)


def direction(m: Market, side: str) -> str | None:
    """The team a bet backs. NO on one team backs its opponent: NO on DET -6.5
    is ATL +6.5."""
    if not m.team or not m.teams:
        return None
    if side == "yes":
        return m.team
    away, home = m.teams
    return home if m.team == away else away


# -- rule checks --------------------------------------------------------------------------------

@dataclass(frozen=True)
class Exposure:
    """Money at risk: an open position, or the unfilled part of a resting ticket."""
    ticker: str
    side: str
    cost: Decimal           # fees included
    resting: bool = False   # an unfilled ticket can still be swapped for a better line


@dataclass(frozen=True)
class Block:
    rule: str
    why: str
    related: tuple[Exposure, ...] = ()


def usd(x) -> str:
    return f"${dec(x).quantize(CENT)}"


def cents(x) -> str:
    return f"{float(dec(x) * 100):.1f}¢"


def check_trade(ticker: str, side: str, q: Quote, held: Iterable[Exposure]) -> list[Block]:
    """Every reason this can't be labeled a trade; empty means it can."""
    m, held, out = parse_market(ticker), list(held), []
    if m.parlay:
        out.append(Block("parlay", "Multi-leg parlays can't be trades."))
    elif not m.nfl:
        out.append(Block("non_nfl", "Only NFL markets can be trades."))
    if m.td_reason:
        out.append(Block("td_market", f"No trades on {m.td_reason}."))
    if q.contracts < 1:
        out.append(Block("size", f"Not even one contract fits in {usd(cfg.STAKE)}."))
    if q.edge < cfg.MIN_EDGE:
        out.append(Block("edge", f"Edge is {cents(q.edge)} after fees; the minimum is {cents(cfg.MIN_EDGE)}."))
    if q.cost > cfg.STAKE:
        out.append(Block("stake", f"Costs {usd(q.cost)} with fees; the limit is {usd(cfg.STAKE)}."))
    if m.game:
        same_game = [h for h in held if parse_market(h.ticker).game == m.game]
        used = sum((h.cost for h in same_game), ZERO)
        if used + q.cost > cfg.MAX_PER_GAME:
            out.append(Block("game_cap", f"{usd(used)} is already on this game; adding {usd(q.cost)} would pass "
                                         f"the {usd(cfg.MAX_PER_GAME)} limit.", tuple(same_game)))
        team = direction(m, side)
        same = tuple(h for h in same_game if team and direction(parse_market(h.ticker), h.side) == team)
        if same:
            out.append(Block("same_team", f"You already have {team} in this game "
                                          f"({', '.join(f'{h.side.upper()} {h.ticker}' for h in same)}).", same))
    return out


def check_gamble(cost, spent) -> list[Block]:
    """Gambles skip the trade rules but can't pass what's left of the season's bucket."""
    left = max(ZERO, cfg.GAMBLE_BUCKET - dec(spent))
    if dec(cost) <= left:
        return []
    why = (f"The {usd(cfg.GAMBLE_BUCKET)} gambling bucket is empty for the season." if not left
           else f"Costs {usd(cost)}, but only {usd(left)} is left in the gambling bucket.")
    return [Block("gamble_bucket", why)]


# -- positions ------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Lot:
    """Contracts bought together and closed together (one row of Kalshi's P&L export)."""
    ticker: str
    side: str
    contracts: Decimal
    entry_price: Decimal
    fees: Decimal
    net: Decimal            # realized P&L after fees
    opened: datetime
    closed: datetime


@dataclass
class Position:
    """Every lot on one market ticker + side."""
    ticker: str
    side: str
    lots: list[Lot] = field(repr=False, default_factory=list)
    label: str = "unplanned"            # trade | gamble | unplanned
    after_fact: bool = False            # labeled by the import, not by a locked ticket
    prob: Decimal | None = None         # my locked probability for this side
    close_price: Decimal | None = None  # this side's bid/ask midpoint at kickoff; None = missing
    kickoff: datetime | None = None     # known once the closing price has been looked up

    @property
    def market(self) -> Market:
        return parse_market(self.ticker)

    @property
    def contracts(self) -> Decimal:
        return sum((l.contracts for l in self.lots), ZERO)

    @property
    def stake(self) -> Decimal:
        """Contracts x entry price. Fees are not in the stake; they come out of net."""
        return sum((l.contracts * l.entry_price for l in self.lots), ZERO)

    @property
    def in_game(self) -> bool:
        """Any of it was bought after kickoff, so a pre-kickoff close says nothing about it."""
        return self.kickoff is not None and any(l.opened >= self.kickoff for l in self.lots)

    @property
    def entry_price(self) -> Decimal:
        return self.stake / self.contracts

    @property
    def fees(self) -> Decimal:
        return sum((l.fees for l in self.lots), ZERO)

    @property
    def net(self) -> Decimal:
        return sum((l.net for l in self.lots), ZERO)

    @property
    def opened(self) -> datetime:
        return min(l.opened for l in self.lots)

    @property
    def closed(self) -> datetime:
        return max(l.closed for l in self.lots)

    @property
    def r(self) -> float:
        return float(self.net / self.stake)


@dataclass(frozen=True)
class TicketTerms:
    """What a saved ticket allows a fill to match: same market and side, bought at or
    under the limit, after the ticket was saved."""
    id: int
    ticker: str
    side: str
    contracts: Decimal
    limit: Decimal
    saved_at: datetime


def match_tickets(lots: Iterable[Lot], tickets: Iterable[TicketTerms]) -> list[tuple[Lot, int | None]]:
    """Assign each lot to a ticket id, oldest fill to oldest ticket, up to the
    ticket's contracts. A lot bigger than what's left on its ticket is split; the
    excess has no ticket (None = unplanned)."""
    tickets = sorted(tickets, key=lambda t: (t.saved_at, t.id))
    left = {t.id: t.contracts for t in tickets}
    out: list[tuple[Lot, int | None]] = []
    for lot in sorted(lots, key=lambda l: (l.opened, l.ticker, l.side)):
        for t in tickets:
            if not left[t.id] or (t.ticker, t.side) != (lot.ticker, lot.side):
                continue
            if lot.opened < t.saved_at or lot.entry_price > t.limit:
                continue
            take = min(left[t.id], lot.contracts)
            left[t.id] -= take
            if take == lot.contracts:
                out.append((lot, t.id))
                lot = None
                break
            share = take / lot.contracts
            part = replace(lot, contracts=take, fees=lot.fees * share, net=lot.net * share)
            out.append((part, t.id))
            lot = replace(lot, contracts=lot.contracts - take, fees=lot.fees - part.fees, net=lot.net - part.net)
        if lot is not None:
            out.append((lot, None))
    return out


def opening_fills(fills: Iterable[Lot]) -> list[Lot]:
    """Fills without the ones that closed a position. Kalshi reports selling YES as a
    NO fill, so contracts opposite to what's held close it instead of being a new bet."""
    held: dict[str, dict[str, Decimal]] = {}
    out = []
    for f in sorted(fills, key=lambda f: f.opened):
        h = held.setdefault(f.ticker, {"yes": ZERO, "no": ZERO})
        other = "no" if f.side == "yes" else "yes"
        closing = min(h[other], f.contracts)
        h[other] -= closing
        opened = f.contracts - closing
        h[f.side] += opened
        if opened:
            out.append(replace(f, contracts=opened, fees=f.fees * opened / f.contracts))
    return out


def group_positions(lots: Iterable[Lot]) -> list[Position]:
    out: dict[tuple[str, str], Position] = {}
    for l in lots:
        out.setdefault((l.ticker, l.side), Position(l.ticker, l.side)).lots.append(l)
    return sorted(out.values(), key=lambda p: (p.opened, p.ticker, p.side))


def season_of(when: datetime) -> int:
    """NFL season year: March onward is the coming season (January 2027 is 2026)."""
    et = when.astimezone(cfg.TZ)
    return et.year if et.month >= 3 else et.year - 1


# -- performance ------------------------------------------------------------------------------------

def information_ratio(returns: Sequence[float]) -> tuple[float | None, float | None]:
    """(IC, IR): IC = mean / sample stdev, IR = IC * sqrt(n). None when undefined
    (under two results, or no variation)."""
    if len(returns) < 2:
        return None, None
    sd = statistics.stdev(returns)
    if sd < 1e-12:
        return None, None
    ic = statistics.fmean(returns) / sd
    return ic, ic * math.sqrt(len(returns))


def performance(positions: Sequence[Position]) -> dict:
    """Record, money and risk-adjusted results. A position wins if it made money
    after fees. equal_roi weights every position the same whatever its stake;
    ir_dollars uses actual dollar P&L, so a gap below `ir` means sizing hurt."""
    ps = [p for p in positions if p.stake > 0]
    n = len(ps)
    staked = sum((p.stake for p in ps), ZERO)
    net = sum((p.net for p in ps), ZERO)
    r = [p.r for p in ps]
    ic, ir = information_ratio(r)
    return {
        "positions": n,
        "wins": sum(p.net > 0 for p in ps),
        "losses": sum(p.net < 0 for p in ps),
        "pushes": sum(p.net == 0 for p in ps),
        "staked": staked,
        "fees": sum((p.fees for p in ps), ZERO),
        "net": net,
        "dollar_roi": float(net / staked) if staked else None,
        "equal_roi": statistics.fmean(r) if r else None,
        "equal_roi_margin": 1.96 * statistics.stdev(r) / math.sqrt(n) if n > 1 else None,
        "ic": ic,
        "ir": ir,
        "ir_dollars": information_ratio([float(p.net) for p in ps])[1],
    }


def ir_by_season(positions: Iterable[Position]) -> dict[int, float | None]:
    by: dict[int, list[float]] = {}
    for p in positions:
        if p.stake > 0:
            by.setdefault(season_of(p.opened), []).append(p.r)
    return {s: information_ratio(r)[1] for s, r in sorted(by.items())}


def breakdown(positions: Iterable[Position]) -> list[dict]:
    """performance() per market type, most bets first."""
    by: dict[str, list[Position]] = {}
    for p in positions:
        by.setdefault(p.market.market_type, []).append(p)
    rows = [{"market_type": k, **performance(v), "small_sample": len(v) < cfg.SMALL_SAMPLE} for k, v in by.items()]
    return sorted(rows, key=lambda r: (-r["positions"], r["market_type"]))


def closing_line(positions: Iterable[Position]) -> dict:
    """Average closing price minus entry price in cents, and how often the close was
    higher than the entry. Positions bought after kickoff, or with no recorded close,
    are only counted."""
    everything = list(positions)
    ps = [p for p in everything if not p.in_game]
    diffs = [float(p.close_price - p.entry_price) * 100 for p in ps if p.close_price is not None]
    return {
        "with_close": len(diffs),
        "missing": len(ps) - len(diffs),
        "in_game": len(everything) - len(ps),
        "avg_cents": statistics.fmean(diffs) if diffs else None,
        "beat_pct": sum(d > 0 for d in diffs) / len(diffs) if diffs else None,
    }


def calibration(positions: Iterable[Position], width: int = 10) -> list[dict]:
    """My locked probability vs. how often the bet won, in `width`-point buckets."""
    by: dict[int, list[Position]] = {}
    for p in positions:
        if p.prob is not None:
            by.setdefault(min(int(p.prob * 100) // width, (100 - 1) // width), []).append(p)
    return [{"from": b * width, "to": (b + 1) * width, "positions": len(ps),
             "avg_prob": statistics.fmean(float(p.prob) for p in ps),
             "win_rate": sum(p.net > 0 for p in ps) / len(ps)} for b, ps in sorted(by.items())]


def step_up(positions: Iterable[Position]) -> list[dict]:
    """Pass/fail for each larger stake, from new trades only: labels locked before the
    bet, not after the fact. Reports; never changes the stake."""
    new = [p for p in positions if p.label == "trade" and not p.after_fact]
    close, net = closing_line(new), sum((p.net for p in new), ZERO)
    beat = close["avg_cents"] is not None and close["avg_cents"] > 0
    return [{"stake": stake, "needed": need, "trades": len(new), "enough": len(new) >= need,
             "beating_close": beat, "missing_close": close["missing"], "profitable": net > 0,
             "pass": len(new) >= need and beat and net > 0} for need, stake in cfg.STEP_UPS]
