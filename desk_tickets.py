"""
Trade Desk bet tickets. The server enforces the order of steps: prices are only
returned for a ticket whose probability is already locked, and every rule in
desk_calc is re-run against a fresh quote when the ticket is saved.

Reads public market data only; it can't place, change or cancel an order
(desk_orders.py). Prices are for the side being bought.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

import desk_calc as dc
import desk_config as cfg
import trade_desk as desk
from desk_orders import Order, gateway
from kalshi_book import public_get
from kalshi_markets import (DEF_GAME_SERIES, DEF_PLAYER_PROP_SERIES, DEF_TEAM_SERIES, GAME_COMBO_SERIES,
                            TEAM_GAME_SERIES, WEEKLY_PLAYER_PROP_SERIES, MarketIndex)

# Market types offered by the picker. Anything else can be entered by ticker.
PICKER_SERIES = {
    **TEAM_GAME_SERIES, **WEEKLY_PLAYER_PROP_SERIES,
    **{k: v for k, v in GAME_COMBO_SERIES.items() if k != "KXNFLFIRSTTDTEAM"},
    **DEF_TEAM_SERIES, **DEF_PLAYER_PROP_SERIES, **DEF_GAME_SERIES,
    "KXNFLFIRSTTD": "First TD", "KXNFLTEAMFIRSTTD": "Team First TD", "KXNFLFIRSTTDTEAM": "First Team to Score a TD",
}
_TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9._-]{2,119}$")
_FIELDS = ("id", "created_at", "ticker", "side", "title", "prob", "discarded", "saved_at", "label", "price",
           "contracts", "fee", "cost", "edge", "taker", "bid", "ask", "filled", "expired")
MAX_COMPARE = 6


class TicketError(ValueError):
    """The request can't be done; the message is shown as is."""


class Blocked(TicketError):
    def __init__(self, blocks: list[dc.Block]):
        super().__init__(" ".join(b.why for b in blocks))
        self.blocks = blocks


def _now() -> str:
    return datetime.now(cfg.TZ).isoformat(timespec="seconds")


# -- picker (never returns a price) ------------------------------------------------------------

def _game_date(game: str) -> date | None:
    try:
        return datetime.strptime(game[:7].title(), "%y%b%d").date()
    except ValueError:
        return None


def games() -> dict:
    out = []
    for g in MarketIndex().get_week_games():
        game = g["event_ticker"].split("-", 1)[1]
        day = _game_date(game)
        if day:
            out.append({"game": game, "away": g["away"], "home": g["home"], "date": day.isoformat()})
    return {"games": sorted(out, key=lambda g: (g["date"], g["game"])),
            "series": [{"series": k, "name": v} for k, v in PICKER_SERIES.items()]}


def markets(game: str, series: str) -> dict:
    """One market type's lines for a game: tickers and titles only."""
    if series not in PICKER_SERIES or not re.fullmatch(r"[A-Z0-9]{10,20}", game):
        raise TicketError("unknown game or market type")
    try:
        found = MarketIndex().get_event_markets(f"{series}-{game}")
    except Exception as e:
        if getattr(getattr(e, "response", None), "status_code", None) != 404:
            raise
        found = []
    # Sorted by title and line, so the order says nothing about the price.
    found.sort(key=lambda m: (re.sub(r"[\d.]+", "", m.get("title") or ""), float(m.get("floor_strike") or 0)))
    return {"markets": [{"ticker": m["ticker"], "title": m.get("title") or m["ticker"]}
                        for m in found if m.get("status") == "active"]}


# -- live book ------------------------------------------------------------------------------------

def _market(ticker: str) -> dict:
    try:
        return public_get(f"/trade-api/v2/markets/{ticker}")["market"]
    except Exception as e:
        if getattr(getattr(e, "response", None), "status_code", None) == 404:
            raise TicketError(f"Kalshi has no market {ticker}") from None
        raise


def fee_model(m: dict) -> dc.FeeModel:
    """The market's live fee structure: the series', unless its event overrides it."""
    event = public_get(f"/trade-api/v2/events/{m['event_ticker']}", {"with_nested_markets": False})["event"]
    series = event.get("series_ticker") or m["event_ticker"].split("-")[0]
    s = public_get(f"/trade-api/v2/series/{series}")["series"]
    kind = event.get("fee_type_override") or s["fee_type"]
    mult = event.get("fee_multiplier_override")
    return dc.FeeModel(kind, dc.dec(s["fee_multiplier"] if mult is None else mult))


class Book:
    """One side of a market. Kalshi lists bids for both sides; a bid for the other
    side at p is an offer of this side at 1 - p."""

    def __init__(self, ticker: str, side: str):
        self.market = _market(ticker)
        self.fees = fee_model(self.market)
        raw = public_get(f"/trade-api/v2/markets/{ticker}/orderbook", {"depth": 10}).get("orderbook_fp") or {}
        level = lambda s: [(Decimal(p), Decimal(n)) for p, n in raw.get(f"{s}_dollars") or []]
        other = "no" if side == "yes" else "yes"
        self.bids = sorted(level(side), reverse=True)
        self.asks = sorted((dc.ONE - p, n) for p, n in level(other))
        self.ticks = dc.price_ticks(self.market.get("price_ranges"))
        self.active = self.market.get("status") == "active"

    @property
    def bid(self) -> Decimal | None:
        return self.bids[0][0] if self.bids else None

    @property
    def ask(self) -> Decimal | None:
        return self.asks[0][0] if self.asks else None


# -- tickets ----------------------------------------------------------------------------------------

def _prob(percent) -> Decimal:
    try:
        p = Decimal(str(percent))
    except InvalidOperation:
        p = Decimal(-1)
    if not (p.is_finite() and 1 <= p <= 99):
        raise TicketError("Enter a probability from 1 to 99%.")
    return (p / 100).quantize(Decimal("0.0001"))


def _get(con, tid) -> dict:
    row = con.execute(f"SELECT {', '.join(_FIELDS)} FROM tickets WHERE id = ?", (tid,)).fetchone()
    if row is None:
        raise TicketError("No such ticket.")
    return dict(zip(_FIELDS, row))


def _draft(con, tid) -> dict:
    t = _get(con, tid)
    if t["saved_at"] or t["discarded"]:
        raise TicketError("This ticket is already saved or discarded.")
    return t


def _log_prob(con, tid, ticker: str, side: str, prob: Decimal) -> None:
    seen = con.execute("SELECT 1 FROM price_views WHERE ticker = ?", (ticker,)).fetchone() is not None
    con.execute("INSERT INTO prob_log(ticket_id, at, side, prob, after_price) VALUES (?, ?, ?, ?, ?)",
                (tid, _now(), side, str(prob), seen))


def lock(ticker: str, side: str, percent) -> dict:
    """Lock a probability and start a draft. A second draft on a market whose price
    was already shown is logged as an after-price entry, so discarding and
    re-entering doesn't make a number blind again."""
    ticker, prob = str(ticker or "").strip().upper(), _prob(percent)
    if side not in ("yes", "no") or not _TICKER_RE.match(ticker):
        raise TicketError("Pick a market and a side.")
    m = _market(ticker)
    if m.get("status") != "active":
        raise TicketError("That market isn't open for trading.")
    with desk._db(write=True) as con:
        tid = con.execute("INSERT INTO tickets(created_at, ticker, side, title, prob) VALUES (?, ?, ?, ?, ?)",
                          (_now(), ticker, side, m.get("title") or ticker, str(prob))).lastrowid
        _log_prob(con, tid, ticker, side, prob)
    return {"id": tid}


def change_prob(tid, percent) -> dict:
    prob = _prob(percent)
    with desk._db(write=True) as con:
        t = _draft(con, tid)
        con.execute("UPDATE tickets SET prob = ? WHERE id = ?", (str(prob), tid))
        _log_prob(con, tid, t["ticker"], t["side"], prob)
    return {"id": tid}


def discard(tid) -> dict:
    with desk._db(write=True) as con:
        _draft(con, tid)
        con.execute("UPDATE tickets SET discarded = 1 WHERE id = ?", (tid,))
    return {"ok": True}


def _evidence(con) -> tuple[dict[int, Decimal], dict[int, Decimal], list[dc.Lot]]:
    """({ticket: contracts filled per the API}, {ticket: contracts filled and since
    closed per the P&L import}, API fills with no ticket)."""
    terms = desk.ticket_terms(con)
    fills = []
    for t, s, n, p, f, at in con.execute("SELECT ticker, side, contracts, price, fee, at FROM api_fills"):
        when = datetime.fromisoformat(at.replace("Z", "+00:00"))
        fills.append(dc.Lot(t, s, Decimal(n), Decimal(p), Decimal(f), dc.ZERO, when, when))
    out, loose = [], []
    fills = dc.opening_fills(fills)
    for lots in (fills, desk.pnl_lots(con)[0]):
        sums: dict[int, Decimal] = {}
        for lot, tid in dc.match_tickets(lots, terms):
            if tid is not None:
                sums[tid] = sums.get(tid, dc.ZERO) + lot.contracts
            elif lots is fills:
                loose.append(lot)
        out.append(sums)
    return out[0], out[1], loose


def saved(con) -> list[dict]:
    """Saved tickets with status, newest first. `committed`: filled cost plus what
    can still fill. `at_risk`: the same, less contracts the P&L import shows closed."""
    api, closed, _ = _evidence(con)
    today = datetime.now(cfg.TZ).date()
    out = []
    for row in con.execute(f"SELECT {', '.join(_FIELDS)} FROM tickets WHERE saved_at IS NOT NULL ORDER BY id DESC"):
        t = dict(zip(_FIELDS, row))
        n, cost = Decimal(t["contracts"]), Decimal(t["cost"])
        filled = min(n, max(Decimal(t["filled"]), api.get(t["id"], dc.ZERO), closed.get(t["id"], dc.ZERO)))
        resting = dc.ZERO if t["expired"] else n - filled
        t["filled"], t["resting"] = filled, resting
        t["status"] = ("filled" if filled == n else "partly filled" if filled else
                       "expired" if t["expired"] else "open")
        t["committed"] = cost * (filled + resting) / n
        t["at_risk"] = cost * (filled - closed.get(t["id"], dc.ZERO) + resting) / n
        day = _game_date(dc.parse_market(t["ticker"]).game or "")
        t["game_over"] = bool(day and day < today)      # still resting? time to mark it
        out.append(t)
    return out


def exposures(con) -> list[tuple[dc.Exposure, dict | None]]:
    """Money at risk now: saved tickets, plus any open position the last API sync
    found that tickets don't explain. The ticket is None for those."""
    out, explained = [], {}
    for t in saved(con):
        key = t["ticker"], t["side"]
        explained[key] = explained.get(key, dc.ZERO) + t["filled"]
        if t["at_risk"] > 0:
            out.append((dc.Exposure(*key, t["at_risk"], resting=not t["filled"]), t))
    for ticker, side, n, cost in con.execute("SELECT ticker, side, contracts, cost FROM api_positions"):
        n = Decimal(n)
        extra = n - explained.get((ticker, side), dc.ZERO)
        if extra > 0:
            out.append((dc.Exposure(ticker, side, Decimal(cost) * extra / n), None))
    return out


def _pick_price(t: dict, book: Book, best_rest: dc.Quote | None) -> Decimal:
    """Default limit: join the best bid, or the highest resting price that clears the
    minimum edge if that's lower. Never crosses the spread."""
    if best_rest and (book.bid is None or best_rest.price < book.bid):
        return best_rest.price
    if book.bid is not None:
        return book.bid
    rest = [p for p in book.ticks if not dc.is_taker(p, book.ask)]
    return rest[-1] if rest else book.ticks[0]


def _price(v, book: Book) -> Decimal:
    try:
        p = Decimal(str(v)) / 100
    except InvalidOperation:
        p = dc.ZERO
    if p not in book.ticks:
        raise TicketError("That isn't a valid limit price for this market.")
    return p


def _contracts(v) -> int:
    if isinstance(v, bool) or not re.fullmatch(r"[1-9]\d{0,5}", str(v)):
        raise TicketError("Contracts must be a whole number.")
    return int(v)


def _row(ticker, side, title, prob, state, tid, taken: dict | None = None) -> dict:
    """One line in the side-by-side: edge if bought now at the ask, and if resting at
    the best bid. A shared yardstick, since each line's own limit price differs."""
    r = {"id": tid, "ticker": ticker, "side": side, "title": title, "prob": prob, "state": state,
         "limit": taken and Decimal(taken["price"]), "bid": None, "ask": None, "edge_ask": None, "edge_bid": None}
    if prob is not None:
        try:
            b = Book(ticker, side)
            r["bid"], r["ask"] = b.bid, b.ask
            if b.ask is not None and b.ask < 1:
                r["edge_ask"] = dc.quote(prob, b.ask, b.fees, b.ask).edge
            if b.bid is not None:
                r["edge_bid"] = dc.quote(prob, b.bid, b.fees, b.ask).edge
        except Exception as e:
            print(f"trade desk: no comparison quote ({type(e).__name__})")
    return r


def _compare(t: dict, held: list, drafts: list[dict]) -> list[dict]:
    """This ticket beside every line backing the same team in the same game: held
    ones, and other drafts whose probability is locked."""
    m = dc.parse_market(t["ticker"])
    team = dc.direction(m, t["side"])
    if not team:
        return []
    same = lambda ticker, side: (o := dc.parse_market(ticker)).game == m.game and dc.direction(o, side) == team
    jobs = [(t["ticker"], t["side"], t["title"], Decimal(t["prob"]), "this ticket", t["id"])]
    for e, h in held:
        if same(e.ticker, e.side):
            jobs.append((e.ticker, e.side, h["title"] if h else e.ticker, h and Decimal(h["prob"]),
                         "resting" if e.resting else "held", h and h["id"], h))
    for d in drafts:
        if d["id"] != t["id"] and same(d["ticker"], d["side"]):
            jobs.append((d["ticker"], d["side"], d["title"], Decimal(d["prob"]), "draft", d["id"]))
    if len(jobs) == 1:
        return []
    with ThreadPoolExecutor(max_workers=MAX_COMPARE) as pool:
        rows = list(pool.map(lambda j: _row(*j), jobs[:MAX_COMPARE]))
    for key in ("edge_ask", "edge_bid"):        # best to buy now, else best to rest
        ranked = [r for r in rows if r[key] is not None]
        if ranked:
            max(ranked, key=lambda r: r[key])["best"] = True
            break
    return rows


def _drafts(con) -> list[dict]:
    rows = con.execute(f"SELECT {', '.join(_FIELDS)} FROM tickets WHERE saved_at IS NULL AND NOT discarded "
                       "ORDER BY id DESC LIMIT 20")
    return [dict(zip(_FIELDS, r)) for r in rows]


def _checks(con, t: dict, q: dc.Quote) -> tuple[list[dc.Block], list[dc.Block]]:
    season = dc.season_of(datetime.now(cfg.TZ))
    return (dc.check_trade(t["ticker"], t["side"], q, [e for e, _ in exposures(con)]),
            dc.check_gamble(q.cost, desk.gamble_spent(season, con=con)))


def quote(tid, price=None, contracts=None) -> dict:
    """Live prices and rule checks for a locked draft. price is in cents. Without one
    it uses the default limit; without contracts, the most that fit the stake."""
    with desk._db() as con:
        t = _draft(con, tid)
    book = Book(t["ticker"], t["side"])
    prob = Decimal(t["prob"])
    best = dc.max_limit(prob, book.fees, book.ask, book.ticks)
    rest = dc.max_limit(prob, book.fees, book.ask, book.ticks, resting_only=True)
    limit = _pick_price(t, book, rest) if price in (None, "") else _price(price, book)
    n = None if contracts in (None, "") else _contracts(contracts)
    q = dc.quote(prob, limit, book.fees, book.ask, contracts=n)
    with desk._db(write=True) as con:
        con.execute("INSERT OR IGNORE INTO price_views VALUES (?, ?)", (t["ticker"], _now()))
        trade, gamble = _checks(con, t, q)
        held, drafts = exposures(con), _drafts(con)
        log = [dict(zip(("at", "side", "prob", "after_price"), r)) for r in con.execute(
            "SELECT at, side, prob, after_price FROM prob_log WHERE ticket_id = ? ORDER BY id", (tid,))]
    compare = _compare(t, held, drafts)
    with desk._db(write=True) as con:       # their prices are on screen now too
        con.executemany("INSERT OR IGNORE INTO price_views VALUES (?, ?)", [(r["ticker"], _now()) for r in compare])
    show = lambda bs: [{"rule": b.rule, "why": b.why} for b in bs]
    return desk._plain({
        "id": tid, "ticker": t["ticker"], "side": t["side"], "title": t["title"], "prob": prob, "prob_log": log,
        "market_type": dc.parse_market(t["ticker"]).market_type, "active": book.active,
        "bid": book.bid, "ask": book.ask,
        "spread": book.ask - book.bid if book.bid is not None and book.ask is not None else None,
        "bids": book.bids[:5], "asks": book.asks[:5],
        "available": sum((n for p, n in book.asks if p <= limit), dc.ZERO),
        "price": limit, "taker": q.taker, "contracts": q.contracts, "fee": q.fee, "cost": q.cost,
        "fee_per_contract": q.fee_per_contract, "edge": q.edge, "min_edge": cfg.MIN_EDGE, "stake": cfg.STAKE,
        "max_limit": best and best.price, "max_limit_taker": bool(best and best.taker),
        "max_resting": rest and rest.price,
        "trade_blocks": show(trade), "gamble_blocks": show(gamble),
        "compare": compare,
    })


def save(tid, price, contracts, label, taker_ok=False) -> dict:
    """Save & copy. Re-prices, re-runs every rule under the write lock, locks the
    label, and returns the text to paste into Kalshi. taker_ok: the page showed that
    this price crosses the spread."""
    if label not in ("trade", "gamble"):
        raise TicketError("Label it a trade or a gamble first.")
    with desk._db() as con:
        t = _draft(con, tid)
    book = Book(t["ticker"], t["side"])
    if not book.active:
        raise TicketError("That market isn't open for trading.")
    limit, n = _price(price, book), _contracts(contracts)
    with desk._db(write=True) as con:
        t = _draft(con, tid)
        q = dc.quote(Decimal(t["prob"]), limit, book.fees, book.ask, contracts=n)
        trade, gamble = _checks(con, t, q)
        if q.taker and taker_ok is not True:
            raise TicketError("The market moved: this price would now cross the spread and pay the taker fee. "
                              "Check the new numbers, then save again.")
        blocks = trade if label == "trade" else gamble
        if blocks:
            raise Blocked(blocks)
        con.execute("UPDATE tickets SET saved_at=?, label=?, price=?, contracts=?, fee=?, cost=?, edge=?, taker=?, "
                    "bid=?, ask=? WHERE id=?",
                    (_now(), label, str(limit), n, str(q.fee), str(q.cost), str(q.edge), q.taker,
                     None if book.bid is None else str(book.bid), None if book.ask is None else str(book.ask), tid))
        # Submit last, inside the transaction: if it fails, the ticket stays a draft.
        sub = gateway().submit(Order(t["ticker"], t["side"], n, limit))
    return {"id": tid, "copy": sub.text, "placed": sub.placed}


def set_status(tid, filled=None, expired=None) -> dict:
    """Record what happened to the order on Kalshi. Price, size and label stay locked."""
    with desk._db(write=True) as con:
        t = _get(con, tid)
        if not t["saved_at"]:
            raise TicketError("Save the ticket first.")
        if filled is not None:
            try:
                n = Decimal(str(filled))
            except InvalidOperation:
                n = Decimal(-1)
            if not (n.is_finite() and 0 <= n <= t["contracts"]):
                raise TicketError(f"Filled must be from 0 to {t['contracts']} contracts.")
            con.execute("UPDATE tickets SET filled = ? WHERE id = ?", (str(n), tid))
        if expired is not None:
            con.execute("UPDATE tickets SET expired = ? WHERE id = ?", (1 if expired is True else 0, tid))
    return {"ok": True}


def overview() -> dict:
    """Drafts (no prices) and saved tickets, plus synced fills that had no ticket."""
    with desk._db() as con:
        tickets, drafts = saved(con), _drafts(con)
        loose = _evidence(con)[2]
        synced = con.execute("SELECT value FROM meta WHERE key = 'synced_at'").fetchone()
        spent = desk.gamble_spent(dc.season_of(datetime.now(cfg.TZ)), con=con)
    order = lambda t: gateway().submit(Order(t["ticker"], t["side"], t["contracts"], Decimal(t["price"]))).text
    keep = ("id", "ticker", "side", "title", "label", "saved_at", "status", "contracts", "expired", "game_over")
    return desk._plain({
        "tickets": [{**{k: t[k] for k in keep}, "filled": t["filled"], "resting": t["resting"],
                     **{k: Decimal(t[k]) for k in ("price", "prob", "cost", "edge")}, "copy": order(t)} for t in tickets],
        "drafts": [{k: d[k] for k in ("id", "ticker", "side", "title")} | {"prob": Decimal(d["prob"])} for d in drafts],
        "unplanned_fills": [{"ticker": l.ticker, "side": l.side, "contracts": l.contracts, "price": l.entry_price,
                             "at": l.opened.isoformat()} for l in reversed(loose)],
        "synced_at": synced[0] if synced else None,
        "gamble_left": max(dc.ZERO, cfg.GAMBLE_BUCKET - spent),
    })
