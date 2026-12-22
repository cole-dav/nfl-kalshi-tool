"""
Read-only Kalshi account sync for the Trade Desk: fills (to match tickets) and open
positions (to count toward the per-game limit).

It uses the owner's env key (sessions.default_client), only through ReadOnly, which
can do nothing but GET, and refuses a key that has any write permission. Where the
env key isn't configured, like the VPS, sync is simply unavailable.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import desk_config as cfg
import sessions
import trade_desk as desk


class SyncUnavailable(RuntimeError):
    pass


class ReadOnly:
    """A Kalshi client reduced to GET."""

    def __init__(self, client):
        self._get, self.key_id = client.get, client.api_key_id

    def get(self, path: str, params: dict | None = None) -> dict:
        return self._get("/trade-api/v2" + path, params)

    def pages(self, path: str, key: str, **params) -> list[dict]:
        out, cursor = [], None
        while True:
            data = self.get(path, {"limit": 200, **params, **({"cursor": cursor} if cursor else {})})
            out += data.get(key) or []
            cursor = data.get("cursor")
            if not cursor:
                return out


def check_read_only(api: ReadOnly) -> None:
    keys = api.get("/api_keys").get("api_keys") or []
    mine = next((k for k in keys if k.get("api_key_id") == api.key_id), None)
    if mine is None or "scopes" not in mine:
        raise SyncUnavailable("Couldn't confirm that the Kalshi key is read-only, so nothing was synced.")
    if any(str(s).split("::")[0] != "read" for s in mine["scopes"]):
        raise SyncUnavailable("This Kalshi key can place orders. Create one with only the read scope and use that.")


def sync(client=None) -> dict:
    client = client or sessions.default_client()
    if client is None:
        raise SyncUnavailable("Kalshi sync isn't set up on this machine.")
    api = ReadOnly(client)
    check_read_only(api)
    since = cfg.TICKETS_LIVE_FROM or cfg.TRACKING_START
    fills = [(f["fill_id"], f["ticker"], f["outcome_side"], f["count_fp"], f[f"{f['outcome_side']}_price_dollars"],
              f["fee_cost"], bool(f["is_taker"]), f["created_time"])
             for f in api.pages("/portfolio/fills", "fills", min_ts=int(since.timestamp()))]
    positions = []
    for p in api.pages("/portfolio/positions", "market_positions", settlement_status="unsettled"):
        n = Decimal(p["position_fp"])
        if n:
            cost = Decimal(p["market_exposure_dollars"]) + Decimal(p["fees_paid_dollars"])
            positions.append((p["ticker"], "yes" if n > 0 else "no", str(abs(n)), str(cost)))
    now = datetime.now(cfg.TZ).isoformat(timespec="seconds")
    with desk._db(write=True) as con:
        before = con.total_changes
        con.executemany("INSERT OR IGNORE INTO api_fills VALUES (?, ?, ?, ?, ?, ?, ?, ?)", fills)
        added = con.total_changes - before
        con.execute("DELETE FROM api_positions")
        con.executemany("INSERT INTO api_positions VALUES (?, ?, ?, ?)", positions)
        con.execute("INSERT OR REPLACE INTO meta VALUES ('synced_at', ?)", (now,))
    return {"new_fills": added, "open_positions": len(positions), "synced_at": now}
