"""P&L import and performance report, on made-up exports."""

from __future__ import annotations

import io
import json
import threading
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta
from decimal import Decimal as D
from http.server import ThreadingHTTPServer

import pytest

import desk_calc as dc
import desk_config as cfg
import trade_desk as td

HEADER = "subtrader_id," + ",".join(td.COLUMNS)


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(td, "DB_PATH", str(tmp_path / "desk.sqlite3"))
    monkeypatch.setattr(cfg, "TICKETS_LIVE_FROM", None)


def row(ticker="KXNFLGAME-26DEC24HOUPHI-PHI", net="0.98", qty="2.00", entry="0.50", side="yes", kind="trade",
        opened="2026-12-20T12:00:00-05:00", fees="0.02"):
    gross = D(net) + D(fees)
    return f"secret-id,{kind},{qty},{ticker},{side},{entry},1.0,{fees},0.0,{gross},{net},2026-12-24T23:00:00-05:00,{opened}"


def export(*rows):
    return "\n".join([HEADER, *rows, ""]).encode()


def test_reimport_adds_nothing_and_keeps_identical_fills():
    data = export(row(), row(), row(ticker="KXSB-28-KC"))
    assert td.import_export(data) == {"rows": 3, "added": 3, "already_had": 0}
    assert td.import_export(data)["added"] == 0
    assert td.import_export(export(row(), row(side="no")))["added"] == 1     # overlapping export
    assert td.report()["performance"]["positions"] == 3


def test_zip_and_account_id_is_not_stored(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("pnl.csv", export(row()))
    assert td.import_export(buf.getvalue())["added"] == 1
    assert b"secret-id" not in (tmp_path / "desk.sqlite3").read_bytes()


@pytest.mark.parametrize("data", [
    b"", b"a,b\n1,2\n", b"PK\x03\x04junk", b"\xff\xfe\x00",
    export(row(), row(net="NaN")), export(row(qty="0")), export(row(side="maybe")),
    export(row(opened="2026-12-20T12:00:00")),
])
def test_bad_exports_change_nothing(data):
    with pytest.raises(td.BadExport):
        td.import_export(data)
    assert td.report()["imported"]["rows"] == 0


def test_labels_filters_and_all_in():
    td.import_export(export(
        row(),
        row(ticker="KXNFLSPREAD-26DEC24HOUPHI-HOU3", qty="30", net="-15.5"),        # $15 stake
        row(ticker="KXNFLTD-26DEC24HOUPHI-HOUX1-1", qty="20", net="1"),             # exactly $10
        row(ticker="KXMVECROSSCATEGORY-S2026ABC-DEF", net="-1"),
        row(ticker="KXNFLGAME-26AUG20HOUPHI-PHI", net="-7", opened="2026-08-25T23:59:59-04:00"),
        row(ticker="", kind="credit", net="0.17", qty="0", side="", fees="0"),
    ))
    r = td.report(label="trade")
    assert {p["market_type"] for p in r["positions"]} == {"Moneyline", "Anytime TD"}
    assert all(p["after_fact"] and p["close"] is None and p["prob"] is None for p in r["positions"])
    assert r["filtered"] and r["performance"]["net"] == pytest.approx(1.98)
    assert r["all_in"]["net"] == pytest.approx(-14.52)          # the filter never hides this
    assert r["imported"]["net"] == pytest.approx(-21.35)        # plus pre-tracking bets and credits
    assert [p["market_type"] for p in td.report(label="gamble")["positions"]] == ["Spread"]
    assert [p["market_type"] for p in td.report(label="unplanned")["positions"]] == ["Parlay"]
    assert not td.report()["filtered"]
    assert td.report(market_type="Spread")["performance"]["positions"] == 1


def test_date_filter_is_inclusive_eastern():
    td.import_export(export(row(opened="2026-12-21T03:00:00+00:00")))       # 10pm ET on the 20th
    n = lambda **k: td.report(**k)["performance"]["positions"]
    assert n(start="2026-12-20", end="2026-12-20") == 1
    assert n(start="2026-12-21") == 0
    for bad in ({"start": "yesterday"}, {"label": "fun"}):
        with pytest.raises(ValueError):
            td.report(**bad)


def test_no_ticket_after_launch_is_unplanned(monkeypatch):
    monkeypatch.setattr(cfg, "TICKETS_LIVE_FROM", datetime(2026, 12, 20, tzinfo=cfg.TZ))
    td.import_export(export(row(), row(side="no", opened="2026-12-19T12:00:00-05:00")))
    assert {p["side"]: p["label"] for p in td.report()["positions"]} == {"yes": "unplanned", "no": "trade"}


# -- report math --

def pos(i, net="1", label="trade", after=False, close=None, prob=None):
    t = datetime(2026, 12, 20, tzinfo=cfg.TZ) + timedelta(minutes=i)
    return dc.Position(f"KXNFLGAME-26DEC24HOUPHI-PHI{i}", "yes", [dc.Lot("x", "yes", D(2), D("0.5"), D(0), D(net), t, t)],
                       label, after, prob and D(prob), close and D(close))


def test_closing_line_counts_missing_and_never_fills_in():
    c = dc.closing_line([pos(1, close="0.55"), pos(2, close="0.48"), pos(3)])
    assert (c["with_close"], c["missing"], c["beat_pct"]) == (2, 1, 0.5)
    assert c["avg_cents"] == pytest.approx(1.5)
    assert dc.closing_line([pos(1)])["avg_cents"] is None


def test_calibration_buckets():
    got = dc.calibration([pos(1, prob="0.60"), pos(2, "-1", prob="0.69"), pos(3, prob="1"), pos(4)])
    assert [(c["from"], c["positions"], c["win_rate"]) for c in got] == [(60, 2, 0.5), (90, 1, 1.0)]


def test_step_up_needs_all_three(monkeypatch):
    monkeypatch.setattr(cfg, "STEP_UPS", ((3, D(5)),))
    good = [pos(i, close="0.55") for i in range(3)]
    check = lambda ps: dc.step_up(ps)[0]
    assert check(good)["pass"]
    assert not check(good[:2] + [pos(9, close="0.55", after=True)])["enough"]       # after-the-fact labels don't count
    assert not check(good[:2] + [pos(9, close="0.55", label="gamble")])["enough"]
    assert not check([pos(i) for i in range(3)])["beating_close"]                   # no closing prices: fail
    assert not check(good[:2] + [pos(9, "-5", close="0.55")])["profitable"]


# -- HTTP --

@pytest.fixture
def base_url():
    server = pytest.importorskip("server")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def test_http_import_and_report(base_url):
    def post(data, ctype="application/octet-stream"):
        req = urllib.request.Request(base_url + "/api/desk/import", data=data, headers={"Content-Type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    assert post(export(row()), "text/plain")[0] == 415
    assert post(b"nope")[0] == 400
    assert post(export(row())) == (200, {"rows": 1, "added": 1, "already_had": 0})
    with urllib.request.urlopen(base_url + "/api/desk/performance?label=trade", timeout=5) as r:
        assert r.headers["Cache-Control"] == "private, no-store"        # never held by the CDN
        assert json.load(r)["performance"]["wins"] == 1
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(base_url + "/api/desk/performance?from=x", timeout=5)
