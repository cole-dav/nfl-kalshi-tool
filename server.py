"""
Local web server for the NFL player research tool.

Run:
  python3 server.py [port]

  Port defaults to $PORT, then 8765; binds $HOST, default 127.0.0.1. GET
  /healthz is a cheap liveness check (see deploy/README.md).

Odds/matchups/injuries browsing needs no Kalshi credentials at all -- market
data reads go through Kalshi's public endpoints. Viewing your own positions
or using the combo/parlay builder requires logging in (POST /api/login with
your own api_key_id + private_key_pem); each session's key lives in server
memory only, keyed by an HttpOnly cookie, and is never written to disk. See
sessions.py.

.env (see .env.example) is optional -- only relevant if you want a default
KALSHI_API_KEY_ID / KALSHI_PRIVATE_KEY_PATH for local CLI debugging via
kalshi_book.py directly. The HTTP server only falls back to it when
KALSHI_DEFAULT_LOGIN=1, and only for direct requests from this machine.

Serves static/index.html at / and JSON at /api/player?name=<player name>.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
import traceback
from datetime import timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv

load_dotenv()

import combo
import madden_ratings as mr
import player_rankings as prk
import player_research as pr
import positions_overview as po
import injury_news as inj
import nflverse_data as nd
import odds_history as oh
import sessions
import snapshots as snap
import team_tendencies as tt
import week_overview as wo
import game_review as gr
import week_feed as wf
import bet_ledger as bl
import player_volume as pvol
import engine_agent as engine
import scenario_sim as sim
import video_index as vi
from collections import defaultdict
from kalshi_markets import MarketIndex
import bdb_tracking as bdb
import viz_lab as lab

SESSION_COOKIE = "sid"

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
WARM_INTERVAL_SECONDS = 10 * 60

# Snapshot TTLs (seconds). Visitors are served the shared payload; at most one
# rebuild per key per TTL reaches upstream. See snapshots.py.
TTL_LIVE = 30          # odds-driven pages: week, game, player, edges
TTL_VOLUME = 300       # trailing 4h prop volume
TTL_NEWS = 30 * 60
TTL_STATIC = 60 * 60   # player list, game logs, video index
SLATE_REFRESH_SECONDS = 30
TTL_HISTORY = 60      # /api/history, /api/movers (recorded prices; see odds_history.py)
MAX_WEEK = 22         # Super Bowl
HISTORY_MIN_HOURS, HISTORY_MAX_HOURS, HISTORY_MAX_TICKERS = 1, 24 * 14, 20
_TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9._-]{0,99}$")

# Player-page warmer: every player with Kalshi props this week is prebuilt, one
# game at a time so that game's markets are fetched once for all its players
# (~3 Kalshi requests per player instead of ~22). Pages are rebuilt once older
# than WARM_MAX_AGE; a full pass is at most every WARM_PASS_SECONDS.
WARM_MAX_AGE = 4 * 60
WARM_PASS_SECONDS = 5 * 60
WARM_GAP_SECONDS = 0.25

SNAPSHOT_DIR = os.path.join(os.path.dirname(__file__), "cache", "snapshots")
SNAPSHOT_MAX_AGE = 6 * 3600   # older saved snapshots aren't reloaded at startup

# Cache-Control for anonymous, shared payloads. Cloudflare honors s-maxage once
# a Cache Rule marks /api/* as eligible; browsers use max-age.
CACHE_LIVE = "public, max-age=15, s-maxage=30, stale-while-revalidate=60"
CACHE_SLOW = "public, max-age=300, s-maxage=600, stale-while-revalidate=1800"
CACHE_PRIVATE = "private, no-store"
# A snapshot served past its TTL while it rebuilds: let the CDN hold it only
# briefly so the UI's follow-up request (see X-Snapshot-Age) gets the new one.
CACHE_STALE = "public, max-age=0, s-maxage=5"

# Engine chat spends the operator's Anthropic credits. Off for public visitors
# unless ENGINE_CHAT_PUBLIC=1, then capped per IP per day.
CHAT_PUBLIC = os.environ.get("ENGINE_CHAT_PUBLIC") == "1"
CHAT_DAILY_LIMIT = int(os.environ.get("ENGINE_CHAT_DAILY_LIMIT", "20"))
_chat_counts: dict[tuple[str, str], int] = {}
_chat_lock = threading.Lock()

# /healthz: process start, and when the slate refresher last finished a pass.
_STARTED_AT = time.time()
_slate_pass_at: float | None = None


# Bodies are leg lists, a chat message with the slip, or a private key.
MAX_BODY_BYTES = 256 * 1024
SOCKET_TIMEOUT = 30  # seconds one read/write may stall; building a response doesn't count


class BodyTooLarge(ValueError):
    pass


def _cache_warmer():
    """Keep nflverse data, rankings and Madden ratings loaded in memory and
    refetch them here when they go stale, so page requests never wait on it."""
    while True:
        for warm in (nd.warm, prk.warm, mr.warm, tt.warm, vi.warm):
            try:
                warm()
            except Exception:
                traceback.print_exc()
        time.sleep(WARM_INTERVAL_SECONDS)


def _slate_refresher():
    """Rebuild the pages every visitor opens first (current week, volume
    ranking) before they go stale, so even the first request after a TTL is
    instant. Per-game and per-player pages refresh on demand (stale entries
    are served while one background rebuild runs)."""
    global _slate_pass_at
    while True:
        for key, build, ttl in (
            ("week:current", lambda: wo.build_week_overview(None), TTL_LIVE),
            ("player_volume", pvol.player_volume_cached, TTL_VOLUME),
        ):
            try:
                snap.refresh(key, build, ttl)
            except Exception:
                traceback.print_exc()
        _slate_pass_at = time.time()
        time.sleep(SLATE_REFRESH_SECONDS)


def _health() -> dict:
    """Liveness for uptime monitors and deploy.sh. In-memory numbers only -- no
    upstream calls. slate_age_s is the age of the current-week payload, which
    the refresher keeps under about TTL_LIVE + SLATE_REFRESH_SECONDS."""
    now = time.time()
    slate_age = snap.age("week:current")
    return {
        "ok": True,
        "uptime_s": int(now - _STARTED_AT),
        "snapshots": snap.count(),
        "slate_age_s": None if slate_age is None else int(slate_age),
        "slate_pass_age_s": None if _slate_pass_at is None else int(now - _slate_pass_at),
    }


def _player_key(row) -> str:
    return "player:" + str(row["gsis_id"])


def _player_build(row):
    return lambda: pr.resolve_and_build(row["full_name"], roster_row=row)


def _slate_pages() -> list[tuple[str, object]]:
    """(event_ticker, roster_row or None for the game page) for this week's
    slate: busiest games first, each game page followed by its players with
    Kalshi props, busiest first."""
    vol = snap.get("player_volume", pvol.player_volume_cached, TTL_VOLUME)
    games = MarketIndex().get_current_week_games()
    team_game = {t: g["event_ticker"] for g in games for t in g["team_codes"]}
    groups: dict[str, list[dict]] = defaultdict(list)
    for p in vol.get("players", []):
        ev = team_game.get(p.get("team"))
        if ev:
            groups[ev].append(p)
    pages: list[tuple[str, object]] = []
    for ev in sorted(groups, key=lambda e: -sum(p["vol"] for p in groups[e])):
        pages.append((ev, None))
        for p in sorted(groups[ev], key=lambda p: -p["vol"]):
            row = nd.find_player_in_roster(name=p["name"])
            if row is not None:
                pages.append((ev, row))
    return pages


def _player_warmer():
    """Prebuild the slate's game and player pages so a visitor's first open of
    any of them is instant. Runs in the background at a gentle pace; visitors'
    own requests share the same Kalshi budget (kalshi_book.MAX_RPS)."""
    time.sleep(20)  # let the slate refresher build the volume ranking first
    while True:
        start, built, failed = time.time(), 0, 0
        try:
            pages = _slate_pages()
        except Exception:
            traceback.print_exc()
            pages = []
        for ev, row in pages:
            if row is None:
                key, build = "game:" + ev.upper(), (lambda ev=ev: wo.build_game_detail(ev))
            else:
                key, build = _player_key(row), _player_build(row)
            age = snap.age(key)
            if age is not None and age < WARM_MAX_AGE:
                continue
            try:
                snap.refresh(key, build, TTL_LIVE)
                built += 1
            except Exception as e:
                failed += 1
                print(f"warmer: {key} failed: {e}")
            time.sleep(WARM_GAP_SECONDS)
        elapsed = time.time() - start
        print(f"warmer: rebuilt {built} of {len(pages)} slate pages ({failed} failed) in {elapsed:.0f}s", flush=True)
        time.sleep(max(30.0, WARM_PASS_SECONDS - elapsed))


def _week_param(qs: dict) -> int | None:
    """?week=N, or None (the current week) when it's missing or not an NFL
    week, so made-up weeks don't each become a cached page."""
    try:
        week = int((qs.get("week") or [""])[0])
    except ValueError:
        return None
    return week if 1 <= week <= MAX_WEEK else None


def _movers(hours: float, kind: str, limit: int) -> dict:
    """Biggest line moves among this week's games, labeled with the matchup."""
    games = snap.get("week:current", lambda: wo.build_week_overview(None), TTL_LIVE).get("games") or []
    by_game = {oh.game_key(g["event_ticker"]): g for g in games}
    data = oh.store().movers(hours, kind, limit, event_suffixes=set(by_game) or None)
    for m in data["movers"]:
        g = by_game.get(oh.game_key(m["event_ticker"]))
        if g:
            m["away"], m["home"], m["game_event"] = g["away"], g["home"], g["event_ticker"]
    return data


def _sanitize(obj):
    """Recursively replace NaN/Inf/NaT with None so json.dumps produces valid JSON."""
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    if isinstance(obj, dict):
        return {k: _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize(v) for v in obj]
    try:
        import pandas as pd
        if obj is pd.NaT or (hasattr(pd, "isna") and not isinstance(obj, (list, dict)) and pd.isna(obj) is True):
            return None
    except Exception:
        pass
    return obj


GZIP_MIN_BYTES = 1024


class Encoded:
    """A JSON body ready to send. Large ones are kept only gzipped: that's
    what Cloudflare and browsers take, and it keeps the snapshots small."""
    __slots__ = ("data", "gzipped")

    def __init__(self, payload):
        body = json.dumps(_sanitize(payload), default=str).encode("utf-8")
        self.gzipped = len(body) >= GZIP_MIN_BYTES
        self.data = gzip.compress(body, 5, mtime=0) if self.gzipped else body


def _snapshot(key: str, build, ttl: float) -> Encoded:
    """snap.get for a payload that goes straight to _send_json."""
    return snap.get_encoded(key, build, ttl, Encoded)


_static_files: dict[str, tuple] = {}  # path -> (mtime_ns, size, body, gzipped, etag)


def _static_file(path: str) -> tuple[bytes, bytes, str]:
    """(body, gzipped body, ETag), re-read when the file changes on disk."""
    st = os.stat(path)
    hit = _static_files.get(path)
    if hit is None or hit[:2] != (st.st_mtime_ns, st.st_size):
        with open(path, "rb") as f:
            body = f.read()
        # Weak: the same tag covers both encodings, and Cloudflare re-compresses.
        etag = f'W/"{hashlib.sha256(body).hexdigest()[:20]}"'
        hit = _static_files[path] = (st.st_mtime_ns, st.st_size, body, gzip.compress(body, 9, mtime=0), etag)
    return hit[2:]


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    tags = [t.strip().removeprefix("W/") for t in (if_none_match or "").split(",")]
    return "*" in tags or etag.removeprefix("W/") in tags


class Handler(BaseHTTPRequestHandler):
    timeout = SOCKET_TIMEOUT  # applied to the socket by StreamRequestHandler

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _session_token(self) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        cookie = SimpleCookie()
        cookie.load(raw)
        morsel = cookie.get(SESSION_COOKIE)
        return morsel.value if morsel else None

    def _is_direct_local(self) -> bool:
        """True only for a browser on this machine hitting the server directly
        -- not via a Cloudflare tunnel, which also connects from loopback but
        adds Cf-Connecting-Ip / X-Forwarded-For and a public Host."""
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            return False
        if self.headers.get("Cf-Connecting-Ip") or self.headers.get("X-Forwarded-For"):
            return False
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        return host in ("127.0.0.1", "localhost", "::1")

    def _session_client(self):
        """The visiting session's own Kalshi client, or None if not logged
        in. With KALSHI_DEFAULT_LOGIN=1, a direct local visitor with no session
        falls back to the owner's env key (for testing); public/tunneled
        visitors never do."""
        client = sessions.get_session(self._session_token())
        if client is None and self._is_direct_local():
            client = sessions.default_client()
        return client

    def _client_ip(self) -> str:
        # Behind the Cloudflare tunnel every request arrives from loopback;
        # only then is Cf-Connecting-Ip trustworthy.
        if self.client_address[0] in ("127.0.0.1", "::1"):
            return self.headers.get("Cf-Connecting-Ip") or self.client_address[0]
        return self.client_address[0]

    def _chat_allowed(self, count: bool = False) -> bool:
        """Direct local use is unlimited; public visitors only with
        ENGINE_CHAT_PUBLIC=1, up to CHAT_DAILY_LIMIT messages per IP per day."""
        if self._is_direct_local():
            return True
        if not CHAT_PUBLIC:
            return False
        key = (self._client_ip(), time.strftime("%Y-%m-%d"))
        with _chat_lock:
            used = _chat_counts.get(key, 0)
            if used >= CHAT_DAILY_LIMIT:
                return False
            if count:
                if len(_chat_counts) > 50000:
                    _chat_counts.clear()
                _chat_counts[key] = used + 1
        return True

    def _send_json(self, payload: dict | Encoded, status: int = 200, set_cookie: str | None = None,
                   cache: str = CACHE_PRIVATE, headers: dict | None = None):
        encoding = None
        if isinstance(payload, Encoded):
            body = payload.data
            if payload.gzipped and self._accepts_gzip():
                encoding = "gzip"
            elif payload.gzipped:
                body = gzip.decompress(body)
        else:
            body = json.dumps(_sanitize(payload), default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache if status == 200 and set_cookie is None else CACHE_PRIVATE)
        if isinstance(payload, Encoded):
            self.send_header("Vary", "Accept-Encoding")
        if encoding:
            self.send_header("Content-Encoding", encoding)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        if set_cookie is not None:
            self.send_header("Set-Cookie", set_cookie)
        self.end_headers()
        self.wfile.write(body)

    def _send_snapshot(self, key: str, build, ttl: float, cache: str = CACHE_LIVE):
        """Serve snapshot `key`. X-Snapshot-Age tells the UI how old it is; a
        stale one (rebuilding in the background) gets a short CDN lifetime."""
        data = _snapshot(key, build, ttl)
        age = snap.age(key) or 0.0
        self._send_json(data, cache=CACHE_STALE if age >= ttl else cache,
                        headers={"X-Snapshot-Age": str(int(age))})

    def _accepts_gzip(self) -> bool:
        for part in (self.headers.get("Accept-Encoding") or "").lower().split(","):
            name, _, params = part.partition(";")
            if name.strip() == "gzip":
                return params.replace(" ", "") not in ("q=0", "q=0.0", "q=0.00", "q=0.000")
        return False

    def _send_file(self, path: str, content_type: str, cache: str = "no-cache"):
        """no-cache means revalidate, so a repeat visit costs a 304, not the file."""
        try:
            body, gz, etag = _static_file(path)
        except FileNotFoundError:
            self.send_response(404)
            self.end_headers()
            return
        fresh = _etag_matches(self.headers.get("If-None-Match"), etag)
        self.send_response(304 if fresh else 200)
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", cache)
        self.send_header("Vary", "Accept-Encoding")
        if fresh:
            self.end_headers()
            return
        if self._accepts_gzip():
            body = gz
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)

        if parsed.path == "/healthz":
            self._send_json(_health(), cache="no-store")
            return

        if parsed.path == "/" or parsed.path == "/index.html":
            self._send_file(os.path.join(STATIC_DIR, "index.html"), "text/html; charset=utf-8")
            return

        if parsed.path == "/api/player":
            qs = parse_qs(parsed.query)
            name = (qs.get("name") or [""])[0].strip()
            if not name:
                self._send_json({"error": "missing 'name' query param"}, status=400)
                return
            try:
                # Logged-in visitors get their own positions attached, so that
                # payload is private. The UI adds acct=1 when connected so a
                # CDN-cached anonymous copy is never served in its place.
                client = self._session_client()
                if client is not None or (parse_qs(parsed.query).get("acct") or [""])[0] == "1":
                    self._send_json(pr.resolve_and_build(name, client=client))
                else:
                    row = pr.resolve_player(name)
                    self._send_snapshot(_player_key(row), _player_build(row), TTL_LIVE)
            except pr.PlayerNotFound as e:
                self._send_json({"error": str(e)}, status=404)
            except Exception as e:
                traceback.print_exc()
                self._send_json({"error": f"internal error: {e}"}, status=500)
            return

        if parsed.path == "/api/gamelog":
            qs = parse_qs(parsed.query)
            gsis_id = (qs.get("id") or [""])[0].strip()
            try:
                season = int((qs.get("season") or [""])[0])
            except ValueError:
                self._send_json({"error": "missing or bad 'season' query param"}, status=400)
                return
            if not gsis_id:
                self._send_json({"error": "missing 'id' query param"}, status=400)
                return
            if not nd.is_log_season(season):  # every season asked for stays in memory
                self._send_json({"error": f"'season' must be within the last {nd.GAME_LOG_SEASONS} seasons"}, status=400)
                return
            try:
                data = _snapshot(f"gamelog:{gsis_id}:{season}", lambda: {
                    "season": season, "games": vi.attach_to_game_log(gsis_id, nd.player_game_log(gsis_id, season))},
                    TTL_STATIC)
                self._send_json(data, cache=CACHE_SLOW)
            except Exception as e:
                traceback.print_exc()
                self._send_json({"error": f"game log lookup failed: {e}"}, status=502)
            return

        if parsed.path == "/api/videos/team":
            team = (parse_qs(parsed.query).get("team") or [""])[0].strip().upper()
            if not team:
                self._send_json({"error": "missing 'team' query param"}, status=400)
                return
            try:
                self._send_json(_snapshot("videos:" + team, lambda: vi.team_season_videos(
                    nd.kalshi_to_nflverse_team(team)), TTL_STATIC), cache=CACHE_SLOW)
            except Exception as e:
                traceback.print_exc()
                self._send_json({"error": f"video lookup failed: {e}"}, status=502)
            return

        if parsed.path == "/api/videos/reel":
            wk = (parse_qs(parsed.query).get("week") or [""])[0].strip()
            if wk and not wk.isdigit():
                self._send_json({"error": "'week' must be a number"}, status=400)
                return
            try:
                self._send_json(_snapshot("videos:reel:" + (wk or "latest"), lambda: vi.week_reel(
                    week=int(wk) if wk else None), TTL_STATIC), cache=CACHE_SLOW)
            except Exception as e:
                traceback.print_exc()
                self._send_json({"error": f"reel lookup failed: {e}"}, status=502)
            return

        if parsed.path == "/api/players":
            try:
                self._send_json(_snapshot("players", lambda: {"players": nd.all_player_names()}, TTL_STATIC),
                                cache=CACHE_SLOW)
            except Exception as e:
                traceback.print_exc()
                self._send_json({"error": f"internal error: {e}"}, status=500)
            return

        if parsed.path == "/api/player_volume":
            try:
                self._send_json(_snapshot("player_volume", pvol.player_volume_cached, TTL_VOLUME), cache=CACHE_LIVE)
            except Exception as e:
                traceback.print_exc()
                self._send_json({"error": f"volume lookup failed: {e}"}, status=502)
            return

        if parsed.path == "/api/injury_news":
            qs = parse_qs(parsed.query)
            name = (qs.get("name") or [""])[0].strip()
            if not name:
                self._send_json({"error": "missing 'name' query param"}, status=400)
                return
            try:
                self._send_json(_snapshot("news:" + name.lower(), lambda: {
                    "name": name, "items": inj.player_injury_news(name)}, TTL_NEWS), cache=CACHE_SLOW)
            except Exception as e:
                traceback.print_exc()
                self._send_json({"error": f"news lookup failed: {e}"}, status=502)
            return

        if parsed.path == "/api/week":
            try:
                week = _week_param(parse_qs(parsed.query))
                if week is not None:
                    self._send_snapshot(f"week:{week}", lambda: wo.build_week_overview(week), TTL_LIVE)
                else:
                    self._send_snapshot("week:current", lambda: wo.build_week_overview(None), TTL_LIVE)
            except Exception as e:
                traceback.print_exc()
                self._send_json({"error": f"internal error: {e}"}, status=500)
            return

        if parsed.path == "/api/feed/results":
            # Graded feed bets with a plain-text report; default: the last 7 days.
            qs = parse_qs(parsed.query)
            try:
                since = (qs.get("since") or [""])[0].strip()
                until = (qs.get("until") or [""])[0].strip()
                now = bl._now()
                self._send_json(bl.results(bl._parse(since) if since else now - timedelta(days=7),
                                           bl._parse(until) if until else now))
            except ValueError:
                self._send_json({"error": "since/until must be ISO timestamps"}, status=400)
            return

        if parsed.path == "/api/feed/grades":
            # Graded bets for one week, sliced by model / prompt version / market, with review verdicts.
            self._send_json(wf.grades(_week_param(parse_qs(parsed.query))))
            return

        if parsed.path in ("/api/feed/audit", "/api/feed/review"):
            # How a preview was written (reasoning summary, engine calls) or a
            # game's full post-game review, including the reviewer's reasoning.
            qs = parse_qs(parsed.query)
            if parsed.path == "/api/feed/audit":
                a = gr.load_audit((qs.get("post_id") or [""])[0].strip())
                body = a and {k: a.get(k) for k in ("post_id", "model", "effort", "created_at", "thinking", "trace",
                                                     "tool_calls")}
            else:
                body = gr.reviews().get((qs.get("game_id") or [""])[0].strip())
            self._send_json(body or {"error": "not found"}, status=200 if body else 404)
            return

        if parsed.path in ("/api/feed", "/api/week_injuries"):
            week = _week_param(parse_qs(parsed.query))
            key = f"week:{week}" if week is not None else "week:current"
            try:
                overview = snap.get(key, lambda: wo.build_week_overview(week), TTL_LIVE)
                if parsed.path == "/api/feed":
                    # can_generate depends on who's asking, so this one stays private
                    self._send_json({**wf.feed(overview), "can_generate": self._is_direct_local()})
                else:
                    self._send_snapshot(f"wkinj:{overview['week']}", lambda: {
                        "week": overview["week"], **wf.week_injuries(overview["games"])}, TTL_NEWS, cache=CACHE_SLOW)
            except Exception as e:
                traceback.print_exc()
                self._send_json({"error": f"internal error: {e}"}, status=500)
            return

        if parsed.path == "/api/team/next":
            team = (parse_qs(parsed.query).get("team") or [""])[0].strip().upper()
            if not team:
                self._send_json({"error": "missing 'team' query param"}, status=400)
                return
            try:
                data = _snapshot("teamnext:" + team, lambda: {"team": team, "game": wo.find_team_next_game(team)}, TTL_LIVE)
                self._send_json(data, cache=CACHE_LIVE)
            except Exception as e:
                traceback.print_exc()
                self._send_json({"error": f"internal error: {e}"}, status=500)
            return

        if parsed.path == "/api/game":
            qs = parse_qs(parsed.query)
            event_ticker = (qs.get("event") or [""])[0].strip()
            if not event_ticker:
                self._send_json({"error": "missing 'event' query param"}, status=400)
                return
            try:
                self._send_snapshot("game:" + event_ticker.upper(), lambda: wo.build_game_detail(event_ticker), TTL_LIVE)
            except ValueError as e:
                self._send_json({"error": str(e)}, status=404)
            except Exception as e:
                traceback.print_exc()
                self._send_json({"error": f"internal error: {e}"}, status=500)
            return

        if parsed.path in ("/api/history", "/api/movers"):
            self._odds_history(parsed.path, parse_qs(parsed.query))
            return

        if parsed.path == "/static/lab.js":
            self._send_file(os.path.join(STATIC_DIR, "lab.js"), "text/javascript; charset=utf-8")
            return

        if parsed.path == "/api/player_ngs":
            # Research-ticket NGS panel: current season only (betting-facing).
            qs = parse_qs(parsed.query)
            name = (qs.get("name") or [""])[0].strip()
            gsis = (qs.get("gsis") or [""])[0].strip()
            if not name:
                self._send_json({"error": "missing 'name' query param"}, status=400)
                return
            try:
                self._send_json(_snapshot(f"ngs:{gsis}:{name.lower()}", lambda: lab.player_ngs(gsis or None, name),
                                         TTL_STATIC), cache=CACHE_SLOW)
            except Exception as e:
                traceback.print_exc()
                self._send_json({"error": f"ngs lookup failed: {e}"}, status=502)
            return

        if parsed.path.startswith("/api/lab/"):
            self._lab(parsed.path[len("/api/lab/"):], parse_qs(parsed.query))
            return

        if parsed.path == "/api/combo/quotes":
            client = self._require_session_client()
            if client is None:
                return
            rfq_id = (parse_qs(parsed.query).get("rfq_id") or [""])[0].strip()
            if not rfq_id:
                self._send_json({"error": "missing 'rfq_id' query param"}, status=400)
                return
            self._combo_call(lambda: combo.get_quotes(rfq_id, client))
            return

        if parsed.path == "/api/positions":
            client = self._require_session_client()
            if client is None:
                return
            try:
                self._send_json(po.build_positions_overview(client))
            except Exception as e:
                traceback.print_exc()
                self._send_json({"error": f"internal error: {e}"}, status=500)
            return

        if parsed.path == "/api/engine/status":
            st = engine.status()
            if not st.get("chat_enabled"):
                st["chat_note"] = "Set ANTHROPIC_API_KEY to enable the engine chat."
            elif not self._chat_allowed():
                st["chat_enabled"] = False
                st["chat_note"] = ("Engine chat isn't available on the public site." if not CHAT_PUBLIC
                                   else f"Daily chat limit reached ({CHAT_DAILY_LIMIT} messages). Try again tomorrow.")
            self._send_json(st)
            return

        if parsed.path == "/api/engine/edges":
            qs = parse_qs(parsed.query)
            event = (qs.get("event") or [""])[0].strip() or None
            kind = (qs.get("kind") or ["all"])[0].strip() or "all"
            try:
                min_edge = float((qs.get("min_edge") or ["0.03"])[0])
            except ValueError:
                self._send_json({"error": "bad 'min_edge' query param"}, status=400)
                return
            min_edge = round(min_edge, 3)
            self._engine_call(lambda: _snapshot(f"edges:{event}:{kind}:{min_edge}",
                                               lambda: engine.edges(event, min_edge, kind), TTL_LIVE),
                              cache=CACHE_LIVE)
            return

        if parsed.path == "/api/session":
            self._send_json({"connected": self._session_client() is not None})
            return

        self.send_response(404)
        self.end_headers()

    def _lab(self, route: str, qs: dict):
        """Viz Lab (static/lab.js): Big Data Bowl replays + nflverse leaderboards/tells/routes + draft classes.
        Historical seasons live only here; betting pages only read the current season."""
        arg = lambda k: (qs.get(k) or [""])[0].strip()
        team = nd.kalshi_to_nflverse_team(arg("team").upper())
        src = arg("src") or "2017"
        game, play = arg("game"), arg("play")
        builds = {
            "bdb/sources": ("lab:bdb:sources", lambda: {"sources": bdb.sources()}),
            "bdb/games": (f"lab:bdb:games:{src}", lambda: {"source": src, "games": bdb.games(src)}),
            "bdb/plays": (f"lab:bdb:plays:{src}:{game}", lambda: bdb.play_list(src, int(game))),
            "bdb/play": (f"lab:bdb:play:{src}:{game}:{play}", lambda: bdb.play_detail(src, int(game), int(play))),
            "leaders": ("lab:leaders", lab.leaderboards),
            "tells": (f"lab:tells:{team}", lambda: lab.tells(team)),
            "routes": (f"lab:routes:{team}", lambda: lab.routes(team)),
            "draft": (f"lab:draft:{arg('group')}:{arg('season')}",
                      lambda: lab.draft_classes(arg("group"), int(arg("season")))),
        }
        if route not in builds:
            self._send_json({"error": "not found"}, status=404)
            return
        if route.startswith("bdb/") and src not in ("2017", "2021"):
            self._send_json({"error": "'src' must be 2017 or 2021"}, status=400)
            return
        if route in ("bdb/plays", "bdb/play") and not game.isdigit():
            self._send_json({"error": "'game' must be a number"}, status=400)
            return
        if route == "bdb/play" and not play.isdigit():
            self._send_json({"error": "'play' must be a number"}, status=400)
            return
        if route in ("tells", "routes") and not team.isalpha():
            self._send_json({"error": "missing 'team' query param"}, status=400)
            return
        if route == "draft" and not arg("season").isdigit():
            self._send_json({"error": "'season' must be a number"}, status=400)
            return
        key, build = builds[route]
        try:
            self._send_json(_snapshot(key, build, TTL_STATIC), cache=CACHE_SLOW)
        except ValueError as e:
            self._send_json({"error": str(e)}, status=404)
        except Exception as e:
            traceback.print_exc()
            self._send_json({"error": f"lab lookup failed: {e}"}, status=502)

    def _odds_history(self, path: str, qs: dict):
        """Recorded Kalshi price history (odds_history.py): shared, CDN-cacheable."""
        arg = lambda k, d="": (qs.get(k) or [d])[0].strip()
        try:
            hours = float(arg("hours", "48" if path == "/api/history" else "24"))
        except ValueError:
            hours = -1
        if not HISTORY_MIN_HOURS <= hours <= HISTORY_MAX_HOURS:
            self._send_json({"error": f"'hours' must be {HISTORY_MIN_HOURS:g}-{HISTORY_MAX_HOURS:g}"}, status=400)
            return
        hours = round(hours, 2)
        if path == "/api/history":
            tickers = sorted({t for t in arg("ticker").upper().split(",") if t})
            if not tickers or len(tickers) > HISTORY_MAX_TICKERS or not all(_TICKER_RE.match(t) for t in tickers):
                self._send_json({"error": f"'ticker' must be 1-{HISTORY_MAX_TICKERS} comma-separated Kalshi tickers"},
                                status=400)
                return
            key, build = f"history:{hours}:{','.join(tickers)}", lambda: oh.store().history(tickers, hours)
        else:
            kind = arg("kind", "all").lower()
            try:
                limit = int(arg("limit", "50"))
            except ValueError:
                limit = 0
            if kind not in ("all", "game", "prop") or not 1 <= limit <= 200:
                self._send_json({"error": "'kind' must be all|game|prop and 'limit' 1-200"}, status=400)
                return
            key, build = f"movers:{hours}:{kind}:{limit}", lambda: _movers(hours, kind, limit)
        try:
            self._send_snapshot(key, build, TTL_HISTORY)
        except Exception as e:
            traceback.print_exc()
            self._send_json({"error": f"history lookup failed: {e}"}, status=500)

    def _read_json(self) -> dict:
        """The JSON object in the body ({} if empty). ValueError on anything else."""
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0:
            raise ValueError("negative Content-Length")
        if length > MAX_BODY_BYTES:
            raise BodyTooLarge
        body = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        return body

    def _read_json_or_reject(self) -> dict | None:
        """The body, or None after answering 400/413."""
        try:
            return self._read_json()
        except BodyTooLarge:
            self._send_json({"error": f"body is over {MAX_BODY_BYTES // 1024} KB"}, status=413)
        except (ValueError, RecursionError):
            self._send_json({"error": "body must be a JSON object"}, status=400)
        return None

    def _require_session_client(self):
        """Returns the visiting session's Kalshi client, or sends a 401 and
        returns None. Used to gate every account-scoped action (positions,
        combo quote/accept) -- there is no server-side fallback account."""
        client = self._session_client()
        if client is None:
            self._send_json({"error": "connect your Kalshi key to use this"}, status=401)
        return client

    def _combo_call(self, fn):
        """Run a combo action, surfacing Kalshi's own error text (e.g.
        INSUFFICIENT_BALANCE, 409 open RFQ) instead of a bare 500."""
        try:
            self._send_json(fn())
        except combo.ComboError as e:
            self._send_json({"error": str(e)}, status=400)
        except RuntimeError as e:  # missing KALSHI_* credentials
            self._send_json({"error": f"Kalshi credentials missing on the server: {e}"}, status=503)
        except Exception as e:
            resp = getattr(e, "response", None)
            if resp is not None:
                self._send_json({"error": f"Kalshi {resp.status_code}: {resp.text[:400]}"}, status=502)
                return
            traceback.print_exc()
            self._send_json({"error": f"internal error: {e}"}, status=500)

    def _engine_call(self, fn, cache: str = CACHE_PRIVATE):
        """Run an engine action: bad input -> 400, no Anthropic key -> 503,
        missing Kalshi credentials -> 503."""
        try:
            self._send_json(fn(), cache=cache)
        except engine.ChatUnavailable as e:
            self._send_json({"error": str(e), "chat_enabled": False}, status=503)
        except (engine.EngineError, sim.ScenarioError, TypeError, ValueError) as e:
            self._send_json({"error": str(e)}, status=400)
        except RuntimeError as e:  # missing KALSHI_* credentials
            self._send_json({"error": f"Kalshi credentials missing on the server: {e}"}, status=503)
        except Exception as e:
            resp = getattr(e, "response", None)
            if resp is not None and getattr(resp, "status_code", None):
                self._send_json({"error": f"upstream {resp.status_code}: {str(getattr(resp, 'text', ''))[:400]}"},
                                status=502)
                return
            traceback.print_exc()
            self._send_json({"error": f"internal error: {e}"}, status=500)

    def do_POST(self):
        parsed = urlparse(self.path)

        if parsed.path == "/api/login":
            body = self._read_json_or_reject()
            if body is None:
                return
            api_key_id = str(body.get("api_key_id") or "").strip()
            private_key_pem = str(body.get("private_key_pem") or "").strip()
            if not api_key_id or not private_key_pem:
                self._send_json({"error": "api_key_id and private_key_pem are required"}, status=400)
                return
            try:
                token = sessions.create_session(api_key_id, private_key_pem)
            except Exception as e:
                resp = getattr(e, "response", None)
                msg = f"Kalshi {resp.status_code}: {resp.text[:300]}" if resp is not None else str(e)[:300]
                self._send_json({"error": f"couldn't authenticate that key: {msg}"}, status=401)
                return
            cookie = f"{SESSION_COOKIE}={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age={sessions.TTL_SECONDS}"
            self._send_json({"ok": True}, set_cookie=cookie)
            return

        if parsed.path == "/api/logout":
            sessions.destroy_session(self._session_token())
            self._send_json({"ok": True}, set_cookie=f"{SESSION_COOKIE}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0")
            return

        body = self._read_json_or_reject()
        if body is None:
            return
        legs = body.get("legs") or []

        if parsed.path == "/api/combo/validate":
            self._combo_call(lambda: combo.validate(legs))
            return
        if parsed.path == "/api/combo/quote":
            client = self._require_session_client()
            if client is None:
                return
            self._combo_call(lambda: combo.request_quote(legs, float(body.get("stake_dollars") or 0), client))
            return
        if parsed.path == "/api/combo/cancel":
            client = self._require_session_client()
            if client is None:
                return
            self._combo_call(lambda: combo.cancel_rfq(str(body.get("rfq_id") or ""), client))
            return
        if parsed.path == "/api/combo/accept":
            client = self._require_session_client()
            if client is None:
                return
            self._combo_call(lambda: combo.accept_quote(
                str(body.get("rfq_id") or ""), str(body.get("quote_id") or ""), str(body.get("side") or ""), client))
            return

        if parsed.path == "/api/engine/price":
            self._engine_call(lambda: sim.price_legs(legs, body.get("scenario")))
            return
        if parsed.path == "/api/engine/scenario":
            self._engine_call(lambda: sim.condition(str(body.get("event") or ""), body.get("constraints")))
            return
        if parsed.path == "/api/engine/ladder":
            self._engine_call(lambda: sim.ladder(
                str(body.get("event") or ""), str(body.get("team") or ""), str(body.get("family") or ""),
                body.get("strikes") or [], body.get("stakes"), body.get("scenario"), bool(body.get("include_ml"))))
            return
        if parsed.path in ("/api/feed/generate", "/api/feed/delete", "/api/feed/promote"):
            # Writing posts spends API credits: operator's own machine only (the CLI on the VPS).
            if not self._is_direct_local():
                self._send_json({"error": "posting to the feed is only available on the operator's machine"}, status=403)
                return
            event = str(body.get("event") or "").strip().upper()
            if not event:
                self._send_json({"error": "event is required"}, status=400)
                return
            if parsed.path == "/api/feed/delete":
                self._send_json({"ok": wf.delete_post(event)})
            elif parsed.path == "/api/feed/promote":
                self._engine_call(lambda: wf.promote(event, str(body.get("model") or "")))
            else:
                self._engine_call(lambda: wf.write_preview(event))
            return
        if parsed.path == "/api/engine/chat":
            if not self._chat_allowed(count=True):
                msg = ("engine chat is only available on the operator's machine" if not CHAT_PUBLIC
                       else f"daily chat limit reached ({CHAT_DAILY_LIMIT} messages)")
                self._send_json({"error": msg, "chat_enabled": False}, status=429 if CHAT_PUBLIC else 403)
                return
            self._engine_call(lambda: engine.chat(
                body.get("message") or "", body.get("slip") or {}, body.get("conversation_id") or None))
            return

        self.send_response(404)
        self.end_headers()


def main():
    # The CLI port wins over PORT. HOST stays loopback unless set: cloudflared
    # connects over loopback, so nothing needs to listen publicly.
    host = os.environ.get("HOST") or "127.0.0.1"
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT") or 8765)
    server = ThreadingHTTPServer((host, port), Handler)
    loaded = snap.enable_persistence(SNAPSHOT_DIR, _sanitize, SNAPSHOT_MAX_AGE)
    print(f"Loaded {loaded} saved snapshots")
    oh.install()  # record prices from every fresh Kalshi fetch (no extra requests)
    threading.Thread(target=_cache_warmer, daemon=True, name="cache-warmer").start()
    threading.Thread(target=_slate_refresher, daemon=True, name="slate-refresher").start()
    threading.Thread(target=_player_warmer, daemon=True, name="player-warmer").start()
    threading.Thread(target=bl.grader_loop, daemon=True, name="bet-grader").start()
    threading.Thread(target=gr.review_loop, daemon=True, name="game-reviewer").start()  # FEED_AUTO_REVIEW=1
    threading.Thread(target=wf.generate_loop, daemon=True, name="preview-writer").start()  # FEED_AUTO_GENERATE=1
    print(f"Serving on http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
