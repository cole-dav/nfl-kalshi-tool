"""
Shared, precomputed API payloads so visitor traffic never fans out upstream.

Every public GET endpoint reads through `get(key, build, ttl)`:

  * fresh entry          -> returned as is
  * stale entry          -> returned as is, and one background thread rebuilds it
  * missing entry        -> built once; concurrent callers for the same key wait
                            for that single build instead of each starting one
  * build fails          -> the last good payload keeps being served

So upstream load (Kalshi, nflverse, Google News, ...) scales with the number of
distinct keys and their TTLs, not with the number of visitors. The server's
refresher thread also calls `refresh()` on the current slate's keys so the
common pages are rebuilt before anyone asks for them.

Entries are capped, least recently used dropped first, in two pools: the
prebuilt pages (PAGE_PREFIXES, whose keys are checked against real players,
games and weeks) and everything else, whose keys are free-form user input. A
flood of junk keys can therefore only push out other lookups, never the pages.
With enable_persistence(), every build is also written to disk (and deleted
with its entry) and reloaded at startup with its saved age, so a restarted
server answers instantly and refreshes stale entries in the background.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import traceback
from collections import OrderedDict
from typing import Any, Callable

MAX_ENTRIES = 2000   # pages
MAX_LOOKUPS = 1000   # everything else
PAGE_PREFIXES = ("week:", "wkinj:", "game:", "player:", "player_volume", "players")

_persist = {"dir": None, "sanitize": None}


class _Entry:
    __slots__ = ("data", "built_at", "ttl", "lock", "refreshing", "wire")

    def __init__(self, ttl: float):
        self.data: Any = None
        self.built_at = 0.0
        self.ttl = ttl
        self.lock = threading.Lock()
        self.refreshing = False
        self.wire: tuple[Any, Any] | None = None  # (data it was made from, encoded form)


_pages: "OrderedDict[str, _Entry]" = OrderedDict()
_lookups: "OrderedDict[str, _Entry]" = OrderedDict()
_lock = threading.Lock()


def _pool(key: str) -> "OrderedDict[str, _Entry]":
    return _pages if key.startswith(PAGE_PREFIXES) else _lookups


def _trim(pool: "OrderedDict[str, _Entry]") -> None:
    """Drop the least recently used entries over the cap, with their files.
    Call with _lock held."""
    cap = MAX_ENTRIES if pool is _pages else MAX_LOOKUPS
    while len(pool) > cap:
        key, _ = pool.popitem(last=False)
        if _persist["dir"]:
            try:
                os.remove(_path(key))
            except OSError:
                pass


def _entry(key: str, ttl: float) -> _Entry:
    pool = _pool(key)
    with _lock:
        e = pool.get(key)
        if e is None:
            e = pool[key] = _Entry(ttl)
            _trim(pool)
        else:
            pool.move_to_end(key)
            e.ttl = ttl
        return e


def _path(key: str) -> str:
    return os.path.join(_persist["dir"], hashlib.sha1(key.encode("utf-8")).hexdigest() + ".json")


def _save(key: str, data: Any) -> None:
    path = _path(key)
    tmp = f"{path}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w") as f:
            json.dump({"key": key, "data": data}, f, default=str)
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError):
        traceback.print_exc()
        try:
            os.remove(tmp)
        except OSError:
            pass


def _build_into(key: str, e: _Entry, build: Callable[[], Any]) -> None:
    pool = _pool(key)
    try:
        data = build()
        if _persist["dir"]:
            data = _persist["sanitize"](data)
            _save(key, data)
    except Exception:
        # A key that never built (unknown game, ...) must not hold a slot.
        with _lock:
            if not e.built_at and pool.get(key) is e:
                del pool[key]
        raise
    e.data, e.built_at = data, time.time()
    with _lock:
        # Dropped while building: put it back, so its file has an owner.
        if key not in pool:
            pool[key] = e
            _trim(pool)


def enable_persistence(directory: str, sanitize: Callable[[Any], Any], max_age: float) -> int:
    """Write every build to `directory` and load what is there now: files
    younger than `max_age` seconds come back with their file's age (served at
    once, rebuilt in the background on first use once past their TTL); older
    ones are deleted.
    `sanitize` turns a payload into plain JSON (NaN/NaT -> None). Returns the
    number of entries loaded."""
    os.makedirs(directory, exist_ok=True)
    _persist["dir"], _persist["sanitize"] = directory, sanitize
    loaded, now = 0, time.time()
    for name in os.listdir(directory):
        path = os.path.join(directory, name)
        try:
            mtime = os.path.getmtime(path)
            if not name.endswith(".json") or now - mtime > max_age:
                os.remove(path)
                continue
            with open(path) as f:
                saved = json.load(f)
        except (OSError, ValueError):
            continue
        e = _entry(saved["key"], 0)
        if not e.built_at:
            e.data, e.built_at = saved["data"], mtime
            loaded += 1
    return loaded


def _background_refresh(key: str, e: _Entry, build: Callable[[], Any]) -> None:
    try:
        with e.lock:
            _build_into(key, e, build)
    except Exception:
        print(f"snapshot refresh failed for {key!r}; serving the previous payload")
        traceback.print_exc()
    finally:
        e.refreshing = False


def _get(key: str, build: Callable[[], Any], ttl: float) -> tuple[_Entry, Any]:
    """The entry and payload for `key`, building it with `build()` at most once per `ttl`
    seconds no matter how many callers. Exceptions from a first build propagate
    (and nothing is cached); later failures keep the last good payload."""
    e = _entry(key, ttl)
    if e.built_at:
        with _lock:
            start = time.time() - e.built_at >= e.ttl and not e.refreshing
            if start:
                e.refreshing = True
        if start:
            threading.Thread(target=_background_refresh, args=(key, e, build), daemon=True,
                             name=f"snapshot:{key[:40]}").start()
        return e, e.data
    with e.lock:
        if not e.built_at:
            _build_into(key, e, build)
        return e, e.data


def get(key: str, build: Callable[[], Any], ttl: float) -> Any:
    """See _get."""
    return _get(key, build, ttl)[1]


def get_encoded(key: str, build: Callable[[], Any], ttl: float, encode: Callable[[Any], Any]) -> Any:
    """`encode(payload)` for `key`, kept until the payload is rebuilt, so
    serving a snapshot again costs no serialization."""
    e, data = _get(key, build, ttl)
    wire = e.wire
    if wire is None or wire[0] is not data:
        wire = e.wire = (data, encode(data))
    return wire[1]


def refresh(key: str, build: Callable[[], Any], ttl: float) -> None:
    """Rebuild `key` now if it is stale or missing (used by the refresher thread,
    which runs this synchronously so it paces its own upstream calls)."""
    e = _entry(key, ttl)
    if e.built_at and time.time() - e.built_at < e.ttl:
        return
    with e.lock:
        if e.built_at and time.time() - e.built_at < e.ttl:
            return
        _build_into(key, e, build)


def age(key: str) -> float | None:
    """Seconds since `key` was last built, or None if it never was."""
    with _lock:
        e = _pool(key).get(key)
    return None if e is None or not e.built_at else time.time() - e.built_at


def count() -> int:
    """Number of snapshots held in memory (built or loaded from disk)."""
    with _lock:
        return sum(1 for pool in (_pages, _lookups) for e in pool.values() if e.built_at)


def clear() -> None:
    with _lock:
        _pages.clear()
        _lookups.clear()
