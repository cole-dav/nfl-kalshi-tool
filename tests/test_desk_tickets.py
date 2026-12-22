"""Bet tickets: price-first order, rules at save time, matching and read-only sync.
Kalshi is faked; these never touch the network."""

from __future__ import annotations

import json
import pathlib
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from decimal import Decimal as D
from http.server import ThreadingHTTPServer

import pytest

import desk_calc as dc
import desk_config as cfg
import desk_orders
import desk_sync
import desk_tickets as dt
import trade_desk as td

ROOT = pathlib.Path(__file__).resolve().parent.parent
ML, SP, NO_HOU = "KXNFLGAME-30DEC24HOUPHI-PHI", "KXNFLSPREAD-30DEC24HOUPHI-PHI3", "KXNFLGAME-30DEC24HOUPHI-HOU"


class Kalshi:
    """ticker -> (yes bid, yes ask); fees per event/series."""
    def __init__(self):
        self.books, self.series, self.event, self.calls = {}, {"fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1}, {}, []

    def __call__(self, path, params=None):
        self.calls.append(path)
        parts = path.split("/")
        if "/series/" in path:
            return {"series": self.series}
        if "/events/" in path:
            return {"event": {"series_ticker": "S", **self.event}}
        t = parts[4]
        bid, ask = self.books.get(t, ("0.50", "0.52"))
        if path.endswith("/orderbook"):
            return {"orderbook_fp": {"yes_dollars": [["0.01", "5"], [bid, "100"]] if bid else [],
                                     "no_dollars": [[str(1 - D(ask)), "40"]] if ask else []}}
        return {"market": {"ticker": t, "event_ticker": t.rsplit("-", 1)[0], "status": "active", "title": "T " + t,
                           "yes_bid_dollars": bid, "yes_ask_dollars": ask,
                           "price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}]}}


@pytest.fixture(autouse=True)
def kalshi(tmp_path, monkeypatch):
    k = Kalshi()
    monkeypatch.setattr(td, "DB_PATH", str(tmp_path / "desk.sqlite3"))
    monkeypatch.setattr(dt, "public_get", k)
    monkeypatch.setattr(cfg, "TICKETS_LIVE_FROM", datetime(2026, 1, 1, tzinfo=cfg.TZ))
    return k


def saved(ticker=ML, side="yes", prob=60, price=50, n=2, label="trade"):
    tid = dt.lock(ticker, side, prob)["id"]
    dt.save(tid, price, n, label)
    return tid


def ticket(tid):
    return next(t for t in dt.overview()["tickets"] if t["id"] == tid)


# -- price first --

def test_no_price_before_the_probability_is_locked(kalshi, monkeypatch):
    class Index:
        def get_event_markets(self, e):
            return [{"ticker": ML, "title": "PHI wins", "status": "active", "yes_bid_dollars": "0.5", "last_price_dollars": "0.51"}]
    monkeypatch.setattr(dt, "MarketIndex", Index)
    assert dt.markets("30DEC24HOUPHI", "KXNFLGAME") == {"markets": [{"ticker": ML, "title": "PHI wins"}]}
    r = dt.lock(ML, "yes", "60")
    assert set(r) == {"id"} and not any("orderbook" in c for c in kalshi.calls)
    assert set(dt.overview()["drafts"][0]) == {"id", "ticker", "side", "title", "prob"}
    with pytest.raises(dt.TicketError):
        dt.quote(999)


@pytest.mark.parametrize("bad", [None, "", "abc", 0, 100, "nan", "inf", 0.6])
def test_bad_probabilities(bad):
    with pytest.raises(dt.TicketError):
        dt.lock(ML, "yes", bad)


def test_probability_edits_are_logged_and_only_the_blind_one_calibrates():
    tid = dt.lock(ML, "yes", 60)["id"]
    dt.change_prob(tid, 61)             # still blind
    dt.quote(tid)
    dt.change_prob(tid, 70)
    log = dt.quote(tid)["prob_log"]
    assert [(float(l["prob"]), l["after_price"]) for l in log] == [(0.60, 0), (0.61, 0), (0.70, 1)]
    with td._db() as con:
        assert td.first_probs(con) == {tid: D("0.61")}
    dt.discard(tid)                     # starting over doesn't make it blind again
    again = dt.lock(ML, "yes", 72)["id"]
    assert dt.quote(again)["prob_log"][0]["after_price"] == 1


# -- quote --

def test_default_rests_at_the_bid_and_sizes_to_the_stake():
    q = dt.quote(dt.lock(ML, "yes", 60)["id"])
    fee = 0.07 * 0.25 * 0.5 * 0.5
    assert (q["bid"], q["ask"], q["price"], q["taker"], q["contracts"]) == (0.5, 0.52, 0.5, False, 5)
    assert q["edge"] == pytest.approx(0.10 - fee, abs=1e-4) and q["cost"] <= 3
    assert (q["max_limit"], q["max_limit_taker"], q["max_resting"]) == (0.54, True, 0.51)
    assert q["trade_blocks"] == []


def test_no_side_uses_the_other_book():
    q = dt.quote(dt.lock(ML, "no", 60)["id"])
    assert (q["bid"], q["ask"], q["asks"][0]) == (0.48, 0.5, [0.5, 100])


def test_default_backs_off_when_the_bid_has_no_edge():
    q = dt.quote(dt.lock(ML, "yes", 50)["id"])
    assert q["price"] == q["max_resting"] == q["max_limit"] == 0.45


def test_crossing_is_flagged_and_uses_event_fee_override(kalshi):
    tid = dt.lock(ML, "yes", 60)["id"]
    q = dt.quote(tid, 52)
    assert q["taker"] and q["available"] == 40
    kalshi.event = {"fee_type_override": "quadratic", "fee_multiplier_override": 0}
    assert dt.quote(tid, 52)["fee"] == 0
    kalshi.event = {"fee_type_override": "something_new"}
    with pytest.raises(dc.UnknownFee):
        dt.quote(tid)
    kalshi.event = {}
    for price in (52.5, 0, 100, "x"):
        with pytest.raises(dt.TicketError):
            dt.quote(tid, price)


def test_empty_book(kalshi):
    kalshi.books[ML] = (None, None)
    q = dt.quote(dt.lock(ML, "yes", 60)["id"])
    assert q["bid"] is None and q["ask"] is None and q["price"] == q["max_resting"] and not q["taker"]


# -- saving --

def test_save_copies_the_order_and_locks(kalshi):
    tid = dt.lock(ML, "yes", 60)["id"]
    with pytest.raises(dt.TicketError):
        dt.save(tid, 50, 2, None)
    r = dt.save(tid, 50, 2, "trade")
    assert r["copy"] == f"{ML} | BUY YES | 2 contracts | limit 50¢" and r["placed"] is False
    for again in (lambda: dt.save(tid, 40, 2, "gamble"), lambda: dt.change_prob(tid, 90), lambda: dt.discard(tid)):
        with pytest.raises(dt.TicketError):
            again()
    assert (ticket(tid)["label"], ticket(tid)["status"]) == ("trade", "open")


def test_save_rechecks_the_live_market(kalshi):
    tid = dt.lock(ML, "yes", 60)["id"]
    dt.quote(tid)
    kalshi.books[ML] = ("0.48", "0.50")         # the ask dropped onto my limit
    with pytest.raises(dt.TicketError, match="cross the spread"):
        dt.save(tid, 50, 2, "trade")
    assert dt.save(tid, 50, 2, "trade", taker_ok=True)["id"] == tid


def rules(ticker, side="yes", prob=60, price=50, n=2):
    tid = dt.lock(ticker, side, prob)["id"]
    try:
        dt.save(tid, price, n, "trade")
    except dt.Blocked as e:
        return {b.rule for b in e.blocks}
    return set()


def test_trade_rules_at_save():
    assert rules(ML, prob=53) == {"edge"}
    assert rules(ML, n=6) == {"stake"}
    assert rules("KXNFLFIRSTTD-30DEC24HOUPHI-PHIX1") == {"td_market"}
    assert rules("KXNBAGAME-30DEC24BOSNYK-BOS") == {"non_nfl"}
    assert rules(ML) == set()
    assert rules(SP) == {"same_team"}
    assert rules(NO_HOU, side="no", price=48) == {"same_team"}        # NO on Houston is Philadelphia again


def test_game_cap_counts_resting_tickets_until_they_expire():
    a = saved("KXNFLTOTAL-30DEC24HOUPHI-45", n=5)
    saved("KXNFLREC-30DEC24HOUPHI-PHIX1-5", n=5)
    assert rules("KXNFLREC-30DEC24HOUPHI-PHIX2-5") == {"game_cap"}
    dt.set_status(a, expired=True)
    assert rules("KXNFLREC-30DEC24HOUPHI-PHIX3-5") == set()


def test_related_lines_side_by_side(kalshi):
    kalshi.books[SP] = ("0.30", "0.32")
    held, draft = saved(ML), dt.lock(SP, "yes", 45)["id"]
    rows = dt.quote(draft)["compare"]
    assert [(r["ticker"], r["state"], bool(r.get("best"))) for r in rows] == [
        (SP, "this ticket", True), (ML, "resting", False)]
    other = dt.lock(NO_HOU, "no", 55)["id"]
    assert {r["state"] for r in dt.quote(other)["compare"]} == {"this ticket", "resting", "draft"}


def test_gamble_bucket(monkeypatch):
    monkeypatch.setattr(cfg, "GAMBLE_BUCKET", D(2))
    a = saved("KXNFLFIRSTTD-30DEC24HOUPHI-PHIX1", n=3, label="gamble")
    tid = dt.lock("KXNFLFIRSTTD-30DEC24HOUPHI-PHIX2", "yes", 60)["id"]
    with pytest.raises(dt.Blocked, match="left in the gambling bucket"):
        dt.save(tid, 50, 3, "gamble")
    dt.set_status(a, expired=True)      # never filled: its money is free again
    dt.save(tid, 50, 3, "gamble")
    assert td.report()["gamble"]["used"] == pytest.approx(dt.overview()["tickets"][0]["cost"])


def test_statuses():
    tid = saved(n=4)
    seen = []
    for change in ({"filled": 1}, {"expired": True}, {"filled": 4}, {"filled": 0}, {"expired": False}):
        dt.set_status(tid, **change)
        seen.append((ticket(tid)["status"], ticket(tid)["resting"]))
    assert seen == [("partly filled", 3), ("partly filled", 0), ("filled", 0), ("expired", 0), ("open", 4)]
    for bad in (5, -1, "x"):
        with pytest.raises(dt.TicketError):
            dt.set_status(tid, filled=bad)


# -- matching --

NOW = datetime.now(cfg.TZ)


def lot(n, price="0.50", minutes=5, side="yes", net="1", ticker=ML):
    t = NOW + timedelta(minutes=minutes)
    return dc.Lot(ticker, side, D(n), D(price), D("0.04"), D(net), t, t)


def test_match_respects_price_time_side_and_size():
    t = dc.TicketTerms(1, ML, "yes", D(3), D("0.50"), NOW)
    ids = lambda *lots: [i for _, i in dc.match_tickets(lots, [t])]
    assert ids(lot(1, "0.51")) == ids(lot(1, minutes=-5)) == ids(lot(1, side="no")) == [None]
    assert ids(lot(2), lot(1, "0.49", 6), lot(1, minutes=7)) == [1, 1, None]
    whole = lot(4)
    parts = dc.match_tickets([whole], [t])
    assert [(l.contracts, i) for l, i in parts] == [(3, 1), (1, None)]
    assert sum(l.net for l, _ in parts) == whole.net and sum(l.fees for l, _ in parts) == whole.fees


def test_imported_result_takes_the_ticket_label_and_blind_probability():
    tid = saved(n=2)
    opened = (NOW + timedelta(minutes=5)).isoformat()
    row = lambda n: f"x,trade,{n},{ML},yes,0.5,1,0.01,0,1,0.99,{opened},{opened}"
    td.import_export("\n".join(["subtrader_id," + ",".join(td.COLUMNS), row(2), row(3)]).encode())
    got = {p["label"]: p for p in td.report()["positions"]}
    assert got["trade"]["prob"] == 0.6 and not got["trade"]["after_fact"] and got["trade"]["contracts"] == 2
    assert got["unplanned"]["contracts"] == 3 and got["unplanned"]["prob"] is None
    assert ticket(tid)["status"] == "filled"
    assert rules(SP) == set()           # closed positions no longer use the game's limit


def test_selling_is_not_an_unplanned_bet():
    got = dc.opening_fills([lot(5), lot(3, side="no", minutes=6), lot(4, side="no", minutes=7)])
    assert [(f.side, f.contracts) for f in got] == [("yes", 5), ("no", 2)]


# -- read-only sync --

class FakeClient:
    api_key_id = "me"

    def __init__(self, scopes):
        self.scopes, self.paths = scopes, []

    def get(self, path, params=None):
        self.paths.append(path)
        if path.endswith("/api_keys"):
            return {"api_keys": [{"api_key_id": "me", "name": "k", "scopes": self.scopes}]}
        if path.endswith("/fills"):
            if not (params or {}).get("cursor"):
                return {"fills": [self.fill("a", ML, 2)], "cursor": "next"}
            return {"fills": [self.fill("b", SP, 1)], "cursor": ""}
        return {"market_positions": [
            {"ticker": ML, "position_fp": "2.00", "market_exposure_dollars": "1.00", "fees_paid_dollars": "0.01"},
            {"ticker": SP, "position_fp": "-4.00", "market_exposure_dollars": "2.00", "fees_paid_dollars": "0.00"},
            {"ticker": "KXSB-31-KC", "position_fp": "0.00", "market_exposure_dollars": "0", "fees_paid_dollars": "1"}]}

    @staticmethod
    def fill(i, ticker, n):
        return {"fill_id": i, "ticker": ticker, "outcome_side": "yes", "count_fp": str(n), "yes_price_dollars": "0.50",
                "no_price_dollars": "0.50", "fee_cost": "0.01", "is_taker": False,
                "created_time": (NOW + timedelta(minutes=5)).isoformat()}


def test_sync_refuses_keys_that_can_write():
    for scopes in (["read", "write"], ["write::trade"], ["read", "write::transfer"]):
        c = FakeClient(scopes)
        with pytest.raises(desk_sync.SyncUnavailable):
            desk_sync.sync(c)
        assert c.paths == ["/trade-api/v2/api_keys"]


def test_sync_fills_tickets_flags_unplanned_and_counts_positions():
    tid = saved(n=2)
    assert desk_sync.sync(FakeClient(["read"]))["new_fills"] == 2
    assert desk_sync.sync(FakeClient(["read"]))["new_fills"] == 0
    assert ticket(tid)["status"] == "filled"
    assert [f["ticker"] for f in dt.overview()["unplanned_fills"]] == [SP]
    with td._db() as con:
        got = [(e.ticker, e.side, e.cost) for e, t in dt.exposures(con) if t is None]
    assert got == [(SP, "no", D("2.00"))]       # the ticketed one isn't counted twice


# -- nothing can place an order --

def test_desk_code_has_no_write_path():
    for name in ("desk_tickets.py", "desk_sync.py", "desk_orders.py", "trade_desk.py", "desk_calc.py"):
        src = (ROOT / name).read_text()
        for word in (".post(", ".put(", ".delete(", ".request(", "import combo", "portfolio/orders", "requests"):
            assert word not in src, (name, word)
    assert isinstance(desk_orders.gateway(), desk_orders.ManualGateway)
    api = desk_sync.ReadOnly(FakeClient(["read"]))
    assert not any(hasattr(api, m) for m in ("post", "put", "delete"))


# -- HTTP --

@pytest.fixture
def post():
    server = pytest.importorskip("server")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def send(path, body, **headers):
        req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}/api/desk/{path}",
                                     json.dumps(body).encode(), {"Content-Type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)
    yield send
    httpd.shutdown()
    httpd.server_close()


def test_http_flow(post, monkeypatch):
    status, r = post("lock", {"ticker": ML, "side": "yes", "prob": "60"})
    assert status == 200 and set(r) == {"id"}
    assert post("quote", {"id": r["id"]})[1]["price"] == 0.5
    assert post("save", {"id": r["id"], "price": 50, "contracts": 9, "label": "trade"})[0] == 409
    assert post("save", {"id": r["id"], "price": 50, "contracts": 2, "label": "trade"})[0] == 200
    assert post("quote", {"id": True})[0] == 400 and post("nope", {"id": 1})[0] == 404
    assert post("lock", {}, **{"Content-Type": "text/plain"})[0] == 415
    # A tunneled visitor never reaches the owner's key.
    monkeypatch.setattr("sessions.default_client", lambda: pytest.fail("used the owner's key"))
    assert post("sync", {}, **{"Cf-Connecting-Ip": "203.0.113.9"})[0] == 403
