"""The public HTTP surface against a real server socket (no upstream calls)."""

from __future__ import annotations

import gzip
import http.client
import json
import os
import socket
import threading
from http.server import ThreadingHTTPServer

import pytest

import nflverse_data as nd
import server
import snapshots as snap


@pytest.fixture
def port():
    snap.clear()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()
    snap.clear()


def request(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        c.request(method, path, body, headers or {})
        r = c.getresponse()
        return r.status, r.headers, r.read()
    finally:
        c.close()


def test_game_log_season_is_bounded(port, monkeypatch):
    asked = []
    monkeypatch.setattr(nd, "player_game_log", lambda gsis, season: asked.append(season) or [])
    cur = nd.current_season()
    offered = nd.player_log_seasons(1990)
    for season in (cur + 1, offered[-1] - 1, 1999, 0, -5):
        assert request(port, "GET", f"/api/gamelog?id=x&season={season}")[0] == 400
    assert asked == []
    for season in offered:  # everything the UI offers still works
        assert request(port, "GET", f"/api/gamelog?id=x&season={season}")[0] == 200
    assert asked == offered


@pytest.mark.parametrize("path", ["/api/login", "/api/combo/validate"])
@pytest.mark.parametrize("body", ["[]", "1", '"x"', "{", "[" * 100_000])
def test_non_object_bodies_are_400(port, path, body):
    assert request(port, "POST", path, body)[0] == 400


@pytest.mark.parametrize("length,status", [("-1", b"400"), ("abc", b"400"), (str(server.MAX_BODY_BYTES + 1), b"413"),
                                           ("99999999999", b"413")])
def test_bad_content_length_is_answered_without_reading(port, length, status):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(f"POST /api/login HTTP/1.1\r\nHost: x\r\nContent-Length: {length}\r\n\r\n".encode())
        assert s.recv(100).split()[1] == status


def test_large_but_allowed_body(port):
    body = json.dumps({"legs": [], "pad": "x" * (server.MAX_BODY_BYTES - 100)})
    assert request(port, "POST", "/no-such-route", body)[0] == 404


@pytest.mark.parametrize("sent", [b"GET / HT", b"POST /api/login HTTP/1.1\r\nContent-Length: 50\r\n\r\n{"])
def test_stalled_connections_are_dropped(port, monkeypatch, sent):
    monkeypatch.setattr(server.Handler, "timeout", 0.2)
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(sent)
        assert s.recv(100) == b""  # closed by the server, not hung


@pytest.mark.parametrize("path,name", [("/", "index.html"), ("/static/lab.js", "lab.js")])
def test_static_files_gzip_and_revalidate(port, path, name):
    with open(os.path.join(server.STATIC_DIR, name), "rb") as f:
        raw = f.read()
    status, h, body = request(port, "GET", path)
    assert (status, body, h["Content-Encoding"]) == (200, raw, None)
    status, h, body = request(port, "GET", path, headers={"Accept-Encoding": "br, gzip"})
    assert h["Content-Encoding"] == "gzip" and gzip.decompress(body) == raw and len(body) < len(raw) / 2
    etag = h["ETag"]
    for sent in (etag, etag.removeprefix("W/"), f'"other", {etag}'):
        status, h, body = request(port, "GET", path, headers={"If-None-Match": sent})
        assert (status, body, h["ETag"]) == (304, b"", etag)
    assert request(port, "GET", path, headers={"If-None-Match": '"old"'})[0] == 200


def test_edited_static_file_is_picked_up(tmp_path):
    f = tmp_path / "a.js"
    f.write_text("one")
    first = server._static_file(str(f))
    f.write_text("three")
    assert server._static_file(str(f))[0] == b"three" and server._static_file(str(f))[2] != first[2]


def test_snapshot_json_is_encoded_once_and_gzipped(port, monkeypatch):
    payload = {"players": [{"name": f"Player {i}", "x": float("nan")} for i in range(200)]}
    monkeypatch.setattr(nd, "all_player_names", lambda: payload["players"])
    encodes = []
    real = server._sanitize
    monkeypatch.setattr(server, "_sanitize", lambda o: (encodes.append(1) if o == {"players": payload["players"]}
                                                        else None) or real(o))
    want = {"players": [{"name": f"Player {i}", "x": None} for i in range(200)]}
    status, h, body = request(port, "GET", "/api/players", headers={"Accept-Encoding": "gzip"})
    assert (status, h["Content-Encoding"], h["Vary"]) == (200, "gzip", "Accept-Encoding")
    assert h["Cache-Control"] == server.CACHE_SLOW and json.loads(gzip.decompress(body)) == want
    for headers in ({}, {"Accept-Encoding": "gzip;q=0"}):
        status, h, body = request(port, "GET", "/api/players", headers=headers)
        assert h["Content-Encoding"] is None and json.loads(body) == want
    assert len(encodes) == 1


def test_encoded_snapshot_follows_a_rebuild():
    snap.clear()
    snap.refresh("k", lambda: "old", 0)
    assert snap.get_encoded("k", lambda: "old", 60, str.upper) == "OLD"
    snap.refresh("k", lambda: "new", 0)
    assert snap.get_encoded("k", lambda: "new", 60, str.upper) == "NEW"
    snap.clear()
