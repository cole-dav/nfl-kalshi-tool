"""
Trade Desk journal: Kalshi realized-P&L imports in SQLite, and the performance
report built from them. The math is in desk_calc.py and the limits in desk_config.py.

Bet history is private: it lives in data/desk/ (gitignored) on the host, the
account id in the export is never stored, and nothing here is logged or cached.
"""

from __future__ import annotations

import contextlib
import csv
import io
import os
import sqlite3
import zipfile
from collections import Counter
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

import desk_calc as dc
import desk_config as cfg

DB_PATH = os.environ.get("DESK_DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                      "data", "desk", "desk.sqlite3"))
MAX_UPLOAD = 10 * 1024 * 1024
LABELS = ("trade", "gamble", "unplanned")

# The export's columns, minus the account id. Amounts stay as Kalshi's own strings.
COLUMNS = ("type", "quantity_fp", "market_ticker", "side", "entry_price_dollars", "exit_price_dollars",
           "open_fees_dollars", "close_fees_dollars", "realized_pnl_without_fees_dollars",
           "realized_pnl_with_fees_dollars", "close_timestamp", "open_timestamp")
_AMOUNTS = tuple(c for c in COLUMNS if c.endswith(("_dollars", "_fp")))

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS pnl_rows(
  id INTEGER PRIMARY KEY,
  imported_at TEXT NOT NULL,
  {", ".join(f"{c} TEXT NOT NULL" for c in COLUMNS)}
);
-- A ticket is a draft from the moment its probability is locked until it is saved
-- (saved_at set). Label, price and contracts never change after that.
CREATE TABLE IF NOT EXISTS tickets(
  id INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL,
  ticker TEXT NOT NULL,
  side TEXT NOT NULL CHECK(side IN ('yes', 'no')),
  title TEXT NOT NULL,
  prob TEXT NOT NULL,
  discarded INTEGER NOT NULL DEFAULT 0,
  saved_at TEXT, label TEXT CHECK(label IN ('trade', 'gamble')),
  price TEXT, contracts INTEGER, fee TEXT, cost TEXT, edge TEXT, taker INTEGER,
  bid TEXT, ask TEXT,
  filled TEXT NOT NULL DEFAULT '0',     -- contracts I marked as filled
  expired INTEGER NOT NULL DEFAULT 0
);
-- Every probability ever entered. after_price: the market's price had been shown.
CREATE TABLE IF NOT EXISTS prob_log(
  id INTEGER PRIMARY KEY, ticket_id INTEGER NOT NULL, at TEXT NOT NULL, side TEXT NOT NULL,
  prob TEXT NOT NULL, after_price INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS price_views(ticker TEXT PRIMARY KEY, first_at TEXT NOT NULL);
-- Read-only copies from the Kalshi API (desk_sync.py).
CREATE TABLE IF NOT EXISTS api_fills(
  fill_id TEXT PRIMARY KEY, ticker TEXT NOT NULL, side TEXT NOT NULL, contracts TEXT NOT NULL,
  price TEXT NOT NULL, fee TEXT NOT NULL, taker INTEGER NOT NULL, at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_positions(
  ticker TEXT PRIMARY KEY, side TEXT NOT NULL, contracts TEXT NOT NULL, cost TEXT NOT NULL
);
-- YES quote at kickoff (desk_closes.py). NULL quote: there was none, so it's missing.
CREATE TABLE IF NOT EXISTS closes(
  ticker TEXT PRIMARY KEY, kickoff TEXT NOT NULL, yes_bid TEXT, yes_ask TEXT, quote_ts INTEGER
);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class BadExport(ValueError):
    """The upload isn't a readable Kalshi realized-P&L export."""


@contextlib.contextmanager
def _db(write: bool = False):
    """One transaction. write=True takes the write lock first, so a rule check and
    the save that depends on it can't interleave with another save."""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    try:
        con.executescript(SCHEMA)
        with con:
            if write:
                con.execute("BEGIN IMMEDIATE")
            yield con
    finally:
        con.close()


# -- import -----------------------------------------------------------------------------------

def _csv_text(data: bytes) -> str:
    if data[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                files = [i for i in z.infolist() if i.filename.lower().endswith(".csv")
                         and not i.filename.startswith("__MACOSX")]
                if len(files) != 1:
                    raise BadExport(f"expected one .csv in the zip, found {len(files)}")
                if files[0].file_size > MAX_UPLOAD:
                    raise BadExport("the .csv in the zip is too large")
                data = z.read(files[0])
        except zipfile.BadZipFile:
            raise BadExport("the zip file is damaged") from None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise BadExport("not a CSV file") from None


def parse_export(data: bytes) -> list[tuple]:
    """Validated rows in COLUMNS order. One bad row rejects the whole file, so a
    total is never quietly short."""
    reader = csv.DictReader(io.StringIO(_csv_text(data)))
    missing = [c for c in COLUMNS if c not in (reader.fieldnames or [])]
    if missing:
        raise BadExport(f"not a Kalshi realized P&L export: missing {', '.join(missing)}")
    rows = []
    for r in reader:
        try:
            amounts = {c: Decimal(r[c]) for c in _AMOUNTS}
            if not all(a.is_finite() for a in amounts.values()):
                raise ValueError("bad amount")
            if any(datetime.fromisoformat(r[c]).tzinfo is None for c in ("open_timestamp", "close_timestamp")):
                raise ValueError("timestamp has no timezone")
            if r["type"] == "trade" and not (r["market_ticker"] and r["side"] in ("yes", "no")
                                             and amounts["quantity_fp"] > 0):
                raise ValueError("incomplete trade")
        except (ValueError, TypeError, InvalidOperation):
            raise BadExport(f"line {reader.line_num} isn't readable; nothing was imported") from None
        rows.append(tuple(r[c] for c in COLUMNS))
    return rows


def import_export(data: bytes) -> dict:
    """Add rows not already stored. Exports overlap, and identical rows are legitimate
    (two equal fills in one second), so each distinct row is topped up to the count in
    the file rather than deduplicated."""
    want = Counter(parse_export(data))
    now = datetime.now(cfg.TZ).isoformat(timespec="seconds")
    cols = ", ".join(COLUMNS)
    added = 0
    with _db(write=True) as con:
        have = Counter(con.execute(f"SELECT {cols} FROM pnl_rows").fetchall())
        for row, n in want.items():
            for _ in range(n - have[row]):
                con.execute(f"INSERT INTO pnl_rows(imported_at, {cols}) VALUES (?{', ?' * len(COLUMNS)})", (now, *row))
                added += 1
    total = sum(want.values())
    return {"rows": total, "added": added, "already_had": total - added}


# -- positions ----------------------------------------------------------------------------------

def label_position(p: dc.Position) -> tuple[str, bool]:
    """(label, after_fact) for a position with no ticket. Before tickets existed the
    label is assigned here: NFL singles are trades unless the stake was over
    HISTORIC_GAMBLE_OVER. Everything else with no ticket is unplanned."""
    m = p.market
    before_tickets = cfg.TICKETS_LIVE_FROM is None or p.opened < cfg.TICKETS_LIVE_FROM
    if before_tickets and m.nfl and not m.draft:
        return ("gamble" if p.stake > cfg.HISTORIC_GAMBLE_OVER else "trade"), True
    return "unplanned", False


def pnl_lots(con) -> tuple[list[dc.Lot], Decimal, int]:
    """(lots, net of every imported row, row count). The net includes credits, which
    belong to no market."""
    rows = [dict(zip(COLUMNS, r)) for r in con.execute(f"SELECT {', '.join(COLUMNS)} FROM pnl_rows")]
    net = sum((Decimal(r["realized_pnl_with_fees_dollars"]) for r in rows), dc.ZERO)
    return [dc.Lot(
        ticker=r["market_ticker"], side=r["side"], contracts=Decimal(r["quantity_fp"]),
        entry_price=Decimal(r["entry_price_dollars"]),
        fees=Decimal(r["open_fees_dollars"]) + Decimal(r["close_fees_dollars"]),
        net=Decimal(r["realized_pnl_with_fees_dollars"]),
        opened=datetime.fromisoformat(r["open_timestamp"]), closed=datetime.fromisoformat(r["close_timestamp"]),
    ) for r in rows if r["type"] == "trade"], net, len(rows)


def ticket_terms(con) -> list[dc.TicketTerms]:
    return [dc.TicketTerms(i, t, s, Decimal(n), Decimal(p), datetime.fromisoformat(at)) for i, t, s, n, p, at in
            con.execute("SELECT id, ticker, side, contracts, price, saved_at FROM tickets WHERE saved_at IS NOT NULL")]


def load() -> tuple[list[dc.Position], Decimal, int]:
    """(positions, net of every imported row, row count). Lots that filled a ticket
    carry its label and first (blind) probability; they never share a position with
    fills that had no ticket."""
    with _db() as con:
        lots, net, rows = pnl_lots(con)
        matched = dc.match_tickets(lots, ticket_terms(con))
        labels = dict(con.execute("SELECT id, label FROM tickets WHERE saved_at IS NOT NULL"))
        first = first_probs(con)
        closes = {r[0]: r[1:] for r in con.execute("SELECT ticker, kickoff, yes_bid, yes_ask FROM closes")}
    positions = []
    for label in ("trade", "gamble"):
        ids = {l: i for l, i in matched if i is not None and labels[i] == label}
        for p in dc.group_positions(ids):
            p.label, p.prob = label, first.get(ids[p.lots[0]])
            positions.append(p)
    for p in dc.group_positions(l for l, i in matched if i is None):
        p.label, p.after_fact = label_position(p)
        positions.append(p)
    for p in positions:
        if p.ticker in closes:
            kickoff, bid, ask = closes[p.ticker]
            p.kickoff = datetime.fromisoformat(kickoff)
            if bid is not None and not p.in_game:
                mid = (Decimal(bid) + Decimal(ask)) / 2
                p.close_price = mid if p.side == "yes" else dc.ONE - mid
    return sorted(positions, key=lambda p: (p.opened, p.ticker, p.side)), net, rows


def first_probs(con) -> dict[int, Decimal]:
    """Each ticket's last probability entered for its side before its price was
    shown. Later edits don't count toward calibration."""
    return {i: Decimal(p) for i, p in con.execute(
        "SELECT l.ticket_id, l.prob FROM prob_log l JOIN tickets t ON t.id = l.ticket_id AND t.side = l.side "
        "WHERE NOT l.after_price ORDER BY l.id")}


def gamble_spent(season: int, positions: list[dc.Position] | None = None, con=None) -> Decimal:
    """Bucket used this season: gambles labeled after the fact, plus every saved
    gamble ticket (its filled part, and the rest while the order can still fill)."""
    if positions is None:
        positions = load()[0]
    used = sum((p.stake + p.fees for p in positions if p.label == "gamble" and p.after_fact
                and p.opened >= cfg.TRACKING_START and dc.season_of(p.opened) == season), dc.ZERO)
    import desk_tickets
    with (contextlib.nullcontext(con) if con else _db()) as c:
        for t in desk_tickets.saved(c):
            if t["label"] == "gamble" and dc.season_of(datetime.fromisoformat(t["saved_at"])) == season:
                used += t["committed"]
    return used


# -- report ---------------------------------------------------------------------------------------

def _day(v: str | None, name: str) -> date | None:
    try:
        return date.fromisoformat(v) if v else None
    except ValueError:
        raise ValueError(f"'{name}' must be a date like 2026-09-10") from None


def _plain(x):
    """Decimals to floats for JSON, after all the exact arithmetic is done."""
    if isinstance(x, Decimal):
        return float(x)
    if isinstance(x, dict):
        return {k: _plain(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_plain(v) for v in x]
    return x


def report(label: str | None = None, market_type: str | None = None, start: str | None = None,
           end: str | None = None) -> dict:
    """Everything the Trade Desk page shows. Only positions first opened on or after
    TRACKING_START count; the dates (inclusive, Eastern) filter on that first open."""
    if label not in (None, "all", *LABELS):
        raise ValueError("'label' must be trade, gamble, unplanned or all")
    d0, d1 = _day(start, "from"), _day(end, "to")
    positions, imported_net, rows = load()
    tracked = [p for p in positions if p.opened >= cfg.TRACKING_START]
    day = lambda p: p.opened.astimezone(cfg.TZ).date()
    shown = [p for p in tracked
             if label in (None, "all", p.label)
             and market_type in (None, p.market.market_type)
             and (d0 is None or day(p) >= d0) and (d1 is None or day(p) <= d1)]
    trades = dc.performance([p for p in tracked if p.label == "trade"])
    season = dc.season_of(datetime.now(cfg.TZ))
    gambled = gamble_spent(season, positions)
    return _plain({
        "imported": {"rows": rows, "net": imported_net},
        "tracking_start": cfg.TRACKING_START.date().isoformat(),
        "market_types": sorted({p.market.market_type for p in tracked}),
        "filtered": len(shown) != len(tracked),
        "performance": dc.performance(shown),
        "all_in": dc.performance(tracked),
        "ir_by_season": [{"season": s, "ir": v} for s, v in dc.ir_by_season(shown).items()],
        "closing_line": dc.closing_line(shown),
        # Finished games whose closing price hasn't been looked up yet.
        "closes_pending": sum(p.kickoff is None and p.market.nfl and p.market.date is not None
                              and p.market.date < datetime.now(cfg.TZ).date() for p in tracked),
        "calibration": dc.calibration(shown),
        "breakdown": dc.breakdown(shown),
        "progress": {"bets": trades["positions"], "target_bets": cfg.TARGET_BETS,
                     "ir": trades["ir"], "target_ir": cfg.TARGET_IR},
        "step_up": dc.step_up(tracked),
        "stake": cfg.STAKE,
        "gamble": {"season": season, "used": gambled, "bucket": cfg.GAMBLE_BUCKET,
                   "left": max(dc.ZERO, cfg.GAMBLE_BUCKET - gambled)},
        "positions": [{
            "ticker": p.ticker, "side": p.side, "market_type": p.market.market_type, "game": p.market.game,
            "label": p.label, "after_fact": p.after_fact, "opened": p.opened.isoformat(),
            "contracts": p.contracts, "entry": p.entry_price, "stake": p.stake, "fees": p.fees, "net": p.net,
            "prob": p.prob, "close": p.close_price, "in_game": p.in_game, "r": p.r if p.stake else None,
        } for p in reversed(shown)],
    })
