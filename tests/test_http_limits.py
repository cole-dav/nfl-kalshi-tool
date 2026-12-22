"""The public HTTP surface against a real server socket (no upstream calls)."""

from __future__ import annotations

import http.client
import json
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
