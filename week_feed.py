"""
Week overview tab: an engine-written preview feed (one post per game) and the
week's notable injuries league-wide, best players (Madden OVR) first.

Posts are written by Claude driving the quant engine: the game's lines and
implied team points, injuries, both teams' production profiles
(advanced_metrics.py: yards over expected, EPA, drive and play-calling
tendencies, NGS key players), tendency reads, the engine's top edges, both
teams' scouting notebooks and recent review lessons
(game_review.py) are handed over up front; the model can price more legs with
the engine tools, then must call publish_preview with a game script for each
offense and defense and the assumptions its bets depend on (checked against the play-by-play after the game). A bet needs an
engine edge and a football reason that agree; passing is allowed. Every
recommended bet is re-priced server-side (engine_agent._price_proposal) before
it's saved, so the numbers on a post always come from the engine, never the
model. Each run's reasoning summary, tool calls and context are saved to
data/feed/audits/<post_id>.json.

Posts live in data/feed/posts.json keyed by event ticker (one per game;
rewriting replaces). A/B runs (generate --ab) write the same game with several
models independently into data/feed/ab.json for side-by-side comparison; the
Week tab shows them and can promote one to the live feed. Generating costs API calls, so the server only allows it
from the operator's own machine; on the VPS use the CLI:

    .venv/bin/python week_feed.py generate [--week N] [--event KXNFLGAME-...] [--missing]
    .venv/bin/python week_feed.py generate --ab claude-sonnet-5-5,claude-opus-5-5   # A/B
    .venv/bin/python week_feed.py review [--game 2026_10_NE_DET | --week N] [--force]
    .venv/bin/python week_feed.py notes [TEAM]
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor

import advanced_metrics as am
import bet_ledger as bl
import comparable_games as cg
import engine_agent as ea
import game_review as gr
import madden_ratings as mr
import nflverse_data as nd

MODEL = "claude-opus-5-5"
EFFORT = "medium"
# Bump when the writer prompt changes meaningfully; results split by it.
# 1: engine-led picks (to 2026-11-11). 2: edge + football case, may pass, assumptions, notebooks.
# 3: production metrics (over expected, EPA, tendencies) replace Madden matchups; game script per team.
# 4: comparable games first (current QB, similar opponents, normal weather, halftime adjustments).
PROMPT_VERSION = 4
MAX_TOKENS = 16000
MAX_TOOL_ITERS = 10
FEED_PATH = os.path.join(os.path.dirname(__file__), "data", "feed", "posts.json")
AB_PATH = os.path.join(os.path.dirname(__file__), "data", "feed", "ab.json")
# $/MTok: input, output, cache read (cache writes bill at 1.25x input)
PRICES = {"claude-opus-5-5": (4.0, 20.0, 0.20), "claude-sonnet-5-5": (2.0, 10.0, 0.20),
          "claude-opus-5": (5.0, 25.0, 0.50), "claude-haiku-4-5": (1.0, 5.0, 0.10)}

_lock = threading.Lock()


# -- top injuries -------------------------------------------------------------------------

def _injury_kind(r: dict) -> str | None:
    """'report' (game status or limited/DNP practice), 'reserve' (IR/PUP/NFI),
    or None for players practicing fully with no game status."""
    status = (r.get("report_status") or "").strip()
    practice = (r.get("practice_status") or "").lower()
    if status in ("IR", "PUP", "NFI") or "reserve" in practice or "pup" in practice:
        return "reserve"
    if status or "did not" in practice or "limited" in practice:
        return "report"
    return None


def week_injuries(games: list[dict]) -> dict:
    """Notable injuries for every team playing in `games` (week-overview game
    dicts, Kalshi team codes), each tagged with its opponent and game."""
    teams = []
    for g in games:
        teams += [(g["away"], g["home"], g), (g["home"], g["away"], g)]

    def one(entry):
        team, opp, g = entry
        try:
            return team, opp, g, mr.injuries_by_ovr(nd.kalshi_to_nflverse_team(team))
        except Exception:
            traceback.print_exc()
            return team, opp, g, []

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(one, teams))
    rows = []
    for team, opp, g, inj in results:
        for r in inj:
            kind = _injury_kind(r)
            if kind:
                rows.append({**r, "team": team, "opp": opp, "home": team == g["home"],
                             "event_ticker": g["event_ticker"], "kind": kind})
    rows.sort(key=lambda r: (-(r["ovr"] or 0), r["full_name"]))
    return {"injuries": rows, "teams": len(teams)}


# -- post store ---------------------------------------------------------------------------

def _load(path: str | None = None) -> dict:
    try:
        with open(path or FEED_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}


def _save(posts: dict, path: str | None = None) -> None:
    path = path or FEED_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(posts, f, default=str)
    os.replace(tmp, path)


def save_post(post: dict) -> None:
    with _lock:
        posts = _load()
        posts[post["event_ticker"]] = post
        _save(posts)


def delete_post(event_ticker: str) -> bool:
    with _lock:
        posts = _load()
        if posts.pop(event_ticker, None) is None:
            return False
        _save(posts)
        return True


def feed(overview: dict) -> dict:
    """Posts for the week in `overview` (build_week_overview output), in
    kickoff order, plus the games that don't have one yet."""
    posts = _load()
    games, out = [], []
    for g in overview["games"]:
        games.append({"event_ticker": g["event_ticker"], "away": g["away"], "home": g["home"],
                      "kickoff": g.get("kickoff"), "schedule": g.get("schedule"), "records": g.get("records"),
                      "has_post": g["event_ticker"] in posts})
        if g["event_ticker"] in posts:
            out.append(posts[g["event_ticker"]])
    ab = _load(AB_PATH)
    week_events = {g["event_ticker"] for g in games}
    ab = {ev: v for ev, v in ab.items() if ev in week_events}
    bets = bl.week_bets(week_events)
    by_id = {b["id"]: b for b in bets}
    for p in out + [v for e in ab.values() for v in e["variants"].values()]:
        for i, b in enumerate(p.get("bets") or []):
            g = by_id.get(f"{p.get('post_id')}:{i}")
            if g:
                b["grade"] = {k: g.get(k) for k in ("outcome", "pnl", "record", "due_at", "graded_at")}
                b["grade"]["legs"] = [l.get("result") for l in g["legs"]]
    _attach_reviews(overview["week"], games, out + [v for e in ab.values() for v in e["variants"].values()])
    notes = gr.all_notes()
    teams = [t for g in games for t in (g["away"], g["home"])]
    return {"week": overview["week"], "weeks": overview["weeks"], "games": games, "posts": out,
            "ab": ab, "scorecard": bl.scorecard(bets),
            "team_notes": {t: {k: notes[t].get(k) for k in ("notes", "week", "updated_at")} for t in teams if t in notes},
            "chat_enabled": ea.chat_enabled(), "model": MODEL, "effort": EFFORT}


def _attach_reviews(week: int, games: list[dict], posts: list[dict]) -> None:
    """Post-game review on each game (g["review"]) and, per post, the verdict
    on each assumption and the reasoning grade (p["review"])."""
    by_game = {(r["away"], r["home"]): r for r in gr.reviews().values() if r.get("week") == week}
    for g in games:
        r = by_game.get((g["away"], g["home"]))
        g["review"] = r and {k: r.get(k) for k in ("game_id", "final", "summary", "engine_review", "lessons",
                                                    "model", "created_at")}
    for p in posts:
        r = by_game.get((p.get("away"), p.get("home")))
        if not r or p.get("error"):
            continue
        checks = {c["index"]: {"verdict": c["verdict"], "evidence": c["evidence"]}
                  for c in r.get("assumption_checks") or [] if c.get("post_id") == p.get("post_id")}
        grade = next((x for x in r.get("reasoning_review") or [] if x.get("post_id") == p.get("post_id")), None)
        p["review"] = {"checks": [checks.get(i) for i in range(len(p.get("assumptions") or []))],
                       "reasoning": grade and {"grade": grade["grade"], "note": grade["note"]},
                       "game": next((g["review"] for g in games if g["away"] == p.get("away")
                                     and g["home"] == p.get("home")), None)}


# -- graded results ---------------------------------------------------------------------------

_FAMILY = {"GAME": "Moneyline", "SPREAD": "Spread", "TOTAL": "Total", "TEAMTOTAL": "Team total",
           "TD": "Anytime TD", "RECYDS": "Rec yards", "REC": "Receptions", "RSHYDS": "Rush yards",
           "PASSYDS": "Pass yards", "PASSCOMP": "Completions", "PASSINT": "Interceptions", "PASSTDS": "Pass TDs"}


def _bet_family(b: dict) -> str:
    if len(b["legs"]) > 1:
        return "Ladder" if b["kind"] == "ladder" else "Parlay"
    fam = b["legs"][0]["market_ticker"].split("-")[0].replace("KXNFL", "")
    return _FAMILY.get(fam, fam.title())


def _prompt_version(b: dict) -> int:
    # bets recorded before the field existed: v2 runs are the ones with an audit
    return b.get("prompt_version") or (2 if gr.load_audit(b["post_id"]) else 1)


def _slice(bets: list[dict]) -> dict:
    done = [b for b in bets if b["graded_at"]]
    w = sum(b["outcome"] == "win" for b in done)
    l = sum(b["outcome"] == "loss" for b in done)
    staked = sum(bl._stake(b) for b in done)
    pnl = round(sum(b["pnl"] for b in done), 4)
    singles = [b for b in done if b["outcome"] != "push" and b.get("fair") is not None and bl._stake(b) == 1]
    return {"n": len(bets), "graded": len(done), "w": w, "l": l, "p": len(done) - w - l, "pnl": pnl,
            "staked": staked, "roi": round(pnl / staked, 4) if staked else None,
            "expected_w": round(sum(b["fair"] for b in singles), 2) if singles else None,
            "avg_edge": round(sum(b["fair"] - b["price"] for b in singles) / len(singles), 4) if singles else None}


def grades(week: int | None = None) -> dict:
    """Graded bets for one week (default: the latest with any graded bet),
    sliced by model x prompt version and by market type, with the
    post-game reviews' assumption verdicts and reasoning grades."""
    ledger = list(bl._load().values())
    rv = gr.reviews()
    weeks = sorted({b["week"] for b in ledger if b.get("week")} | {r["week"] for r in rv.values() if r.get("week")})
    if week is None:
        graded = [b["week"] for b in ledger if b["graded_at"] and b.get("week")]
        week = max(graded) if graded else (weeks[-1] if weeks else None)
    bets = sorted((b for b in ledger if b.get("week") == week),
                  key=lambda b: (b.get("kickoff") or "", b["matchup"], b.get("model") or "", b["id"]))
    for b in bets:
        b["prompt_version"] = _prompt_version(b)
        b["family"] = _bet_family(b)
    by_model, by_family = {}, {}
    for b in bets:
        by_model.setdefault(((b.get("model") or "?"), b["prompt_version"]), []).append(b)
        by_family.setdefault(b["family"], []).append(b)
    # every week's bets, not just this one's, so use the fallback for pre-field bets
    post_model = {b["post_id"]: (b.get("model"), _prompt_version(b)) for b in ledger}
    for src in (_load(), *(e["variants"] for e in _load(AB_PATH).values())):
        for p in src.values():
            if p.get("post_id") and not p.get("error"):
                post_model.setdefault(p["post_id"], (p.get("model"), p.get("prompt_version") or 2))
    checks, reasoning, games = {}, {}, []
    for r in sorted((r for r in rv.values() if r.get("week") == week), key=lambda r: r["game_id"]):
        for c in r.get("assumption_checks") or []:
            key = "%s|%s" % post_model.get(c.get("post_id"), ("?", 2))
            checks.setdefault(key, {}).setdefault(c["verdict"], 0)
            checks[key][c["verdict"]] += 1
        for c in r.get("reasoning_review") or []:
            key = "%s|%s" % post_model.get(c.get("post_id"), ("?", 2))
            reasoning.setdefault(key, {}).setdefault(c["grade"], 0)
            reasoning[key][c["grade"]] += 1
        games.append({k: r.get(k) for k in ("game_id", "matchup", "away", "home", "final", "summary",
                                             "engine_review", "lessons", "reasoning_review", "assumption_checks")})
    slim = [{k: b.get(k) for k in ("id", "post_id", "matchup", "kickoff", "model", "prompt_version", "family",
                                   "sources", "title", "kind", "legs", "price", "fair", "outcome", "pnl",
                                   "record", "graded_at", "due_at")} for b in bets]
    return {"week": week, "weeks": weeks, "overall": _slice(bets),
            "by_model": [{"model": m, "prompt_version": v, **_slice(bs)} for (m, v), bs in sorted(by_model.items())],
            "by_family": sorted(({"family": f, **_slice(bs)} for f, bs in by_family.items()),
                                key=lambda r: (-r["n"], r["family"])),
            "assumptions": checks, "reasoning": reasoning, "games": games, "bets": slim,
            "prompt_versions": {"1": "Engine-led: bet the engine's top edge, story written around it",
                                "2": "Edge + football case must agree, may pass, assumptions, team notebooks",
                                "3": "v2 built on production metrics (over expected, EPA, tendencies), "
                                     "Madden only for injuries, game script per team",
                                "4": "v3 reading comparable games first: current QB, similar opponents, "
                                     "normal weather, halftime adjustments"}}


# -- game context handed to the model -------------------------------------------------------

def _quote(q: dict | None) -> dict | None:
    if not q:
        return None
    return {k: q.get(k) for k in ("ticker", "team", "line", "yes_bid", "yes_ask", "implied_prob_yes") if q.get(k) is not None}


def _implied(detail: dict) -> dict | None:
    """Points per team implied by the Kalshi spread + total."""
    sp, tot = detail.get("spread"), detail.get("total")
    if not sp or not tot or sp.get("line") is None or tot.get("line") is None:
        return None
    fav = sp.get("team") or sp.get("team_code")
    if fav not in (detail["away"], detail["home"]):
        return None
    dog = detail["home"] if fav == detail["away"] else detail["away"]
    m, t = float(sp["line"]), float(tot["line"])
    return {fav: round((t + m) / 2, 1), dog: round((t - m) / 2, 1)}


def game_context(detail: dict) -> dict:
    """Compact, model-facing summary of build_game_detail output plus both
    teams' production profiles. Madden ratings only ride along on the injury
    list (how much a missing player matters), not as matchup evidence."""
    away, home = detail["away"], detail["home"]
    ctx = {
        "event": detail.get("event_ticker"), "matchup": f"{away} @ {home}", "kickoff": detail.get("kickoff"),
        "records": detail.get("records"),
        "lines": {"moneyline": {s: _quote(q) for s, q in (detail.get("moneyline") or {}).items()},
                  "spread": _quote(detail.get("spread")), "total": _quote(detail.get("total")),
                  "team_totals": {s: _quote(q) for s, q in (detail.get("team_totals") or {}).items()}},
        "implied_points": _implied(detail),
        "injuries": {}, "tendency_reads": [],
    }
    nv_away, nv_home = nd.kalshi_to_nflverse_team(away), nd.kalshi_to_nflverse_team(home)
    try:
        ctx["comparable_games"] = cg.matchup(nv_away, nv_home)
    except Exception as e:
        traceback.print_exc()
        ctx["comparable_games"] = {"error": str(e)}
    try:
        ctx["team_profiles"] = am.matchup_profile(nv_away, nv_home)
    except Exception as e:
        traceback.print_exc()
        ctx["team_profiles"] = {"error": str(e)}
    for side, team in (("away", away), ("home", home)):
        rows = [r for r in (detail.get("injuries") or {}).get(side) or [] if _injury_kind(r)]
        ctx["injuries"][team] = [
            {"player": r["full_name"], "pos": r.get("position"), "madden_ovr": r.get("ovr"),
             "game_status": r.get("report_status"), "practice": r.get("practice_status"),
             "injury": r.get("report_primary_injury") or r.get("practice_primary_injury")}
            for r in rows[:14]]
    td = detail.get("tendencies") or {}
    for s in td.get("sides") or []:
        ctx["tendency_reads"] += [r.get("text") for r in s.get("reads") or [] if r.get("text")][:6]
    return ctx


def _edges(event_ticker: str) -> list[dict]:
    try:
        res = ea.edges(event_ticker, 0.02, "all")
    except Exception as e:
        return [{"error": str(e)}]
    return [{**ea._compact_edge(r), "volume": round(r.get("volume") or 0)}
            for r in res["edges"] if r.get("confidence") != "low"][:15]


# -- the writer ---------------------------------------------------------------------------

_BET = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "kind": {"type": "string", "enum": ["single", "parlay", "ladder"]},
        "rationale": {"type": "string", "description": "One or two sentences tying the bet to the write-up."},
        "legs": {"type": "array", "items": ea._LEG},
    },
    "required": ["title", "kind", "rationale", "legs"],
    "additionalProperties": False,
}

PUBLISH_TOOL = ea._tool(
    "publish_preview",
    "Publish the finished game preview to the week feed. Call exactly once, at the end. The server re-prices "
    "every bet leg with the engine before it's shown.",
    {
        "headline": {"type": "string", "description": "Punchy one-line headline, under 80 characters."},
        "lean": {"type": "string", "description": "The side you like in a few words, e.g. 'NYG -2.5' or 'Under 41.5'."},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        "writeup": {"type": "string", "description": "Markdown, 120-220 words: the injuries that matter, the "
                                                     "matchups the numbers point to, how the game likely unfolds, and why."},
        "game_script": {"type": "array", "description": "Exactly two entries, away team first.", "items": {
            "type": "object",
            "properties": {
                "team": {"type": "string", "description": "Kalshi team code."},
                "projected_points": {"type": "number"},
                "offense": {"type": "string", "description": "1-2 sentences: how this offense attacks this defense "
                                                             "(run/pass mix, pace, who gets the volume, where it "
                                                             "succeeds or stalls), with the numbers behind it."},
                "defense": {"type": "string", "description": "1-2 sentences: what this defense takes away from the "
                                                             "opposing offense and what it gives up, with numbers."},
            },
            "required": ["team", "projected_points", "offense", "defense"], "additionalProperties": False}},
        "key_injuries": {"type": "array", "items": {
            "type": "object",
            "properties": {"team": {"type": "string"}, "player": {"type": "string"},
                           "impact": {"type": "string", "description": "A few words on why it matters."}},
            "required": ["team", "player", "impact"], "additionalProperties": False}},
        "key_matchups": {"type": "array", "items": {
            "type": "object",
            "properties": {"title": {"type": "string", "description": "e.g. 'NYG pass rush vs WAS protection'"},
                           "note": {"type": "string"}},
            "required": ["title", "note"], "additionalProperties": False}},
        "assumptions": {"type": "array", "description": "2-5 specific, checkable claims your lean and bets depend on.",
                        "items": {
            "type": "object",
            "properties": {"team": {"type": "string", "description": "Team the claim is about (Kalshi code)."},
                           "claim": {"type": "string", "description": "e.g. 'DET averages under 4.0 YPC on runs to the right'"},
                           "check": {"type": "string", "description": "How the play-by-play will confirm or refute it."}},
            "required": ["team", "claim", "check"], "additionalProperties": False}},
        "bets": {"type": "array", "items": _BET, "description": "0-3 bets. Empty is fine: say why in pass_reason."},
        "pass_reason": {"type": "string", "description": "If bets is empty, why; otherwise ''."},
    },
    ["headline", "lean", "confidence", "writeup", "game_script", "key_injuries", "key_matchups", "assumptions",
     "bets", "pass_reason"],
)

def _writer_tool(t: dict) -> dict:
    """The engine tool without scenario inputs: strict schemas are capped at 24
    optional parameters in total, and the constraint object alone has 11."""
    schema = t["input_schema"]
    props = {k: v for k, v in schema["properties"].items() if k not in ("scenario", "stakes")}
    return {**t, "input_schema": {**schema, "properties": props}}


WRITER_TOOLS = [_writer_tool(t) for t in ea.TOOLS
                if t["name"] not in ("propose_bets", "simulate_scenario")] + [PUBLISH_TOOL]

SYSTEM_PROMPT = """You write the game previews in the weekly feed of an NFL research tool for Kalshi prediction markets. Readers are bettors who want a sharp, honest take on each game and only the bets that hold up.

Each request gives you one game's context:
- Kalshi lines, including team totals, and implied_points (each team's points implied by the spread and total).
- comparable_games, per team: the offense against defenses ranked like this opponent's, and the defense against offenses ranked like this one (normal-weather games; a with-weather version, tagged, when that leaves under 2 games); after a QB change, the current starter's games (weather games kept and tagged); the last 4 normal-weather games; plan_shift_neutral_pass (how the team's neutral pass rate moved against similar opponents); first- vs second-half EPA with the rank of each unit's change after halftime (1 = improves most); and a one-line game log with opponent ranks, both starting QBs and weather.
- team_profiles: each team's season offense and defense from play-by-play and Next Gen Stats, with league rank (1 = best of 32, or highest for pure tendencies like pass rate) and league average. Early-season rates are regressed toward last season. Offense: pass_yds_oe_per_att (passing yards over expected per attempt), cpoe, yac_oe, rush_yds_oe_per_att, EPA per play and per rush, success and explosive rates, sack rate, 3-and-out, 3rd-down and TD-drive rates, red-zone trips and TD %, points by half, and play calling (neutral pass rate, pass rate over expected, first-15 pass rate, pass rate leading/trailing, pace, target shares, aDOT, deep rate). Defense: the same allowed, including passing yards over expected and CPOE allowed, and EPA per target allowed to WR/TE/RB.
- key_players_ngs: each team's QBs, backs and top targets (CPOE, time to throw, rush yards over expected, stacked-box rate, separation, YAC over expected, air-yard share). These are season numbers: check the injury report before treating a player as active.
- Both injury reports. madden_ovr is there only as a rough guide to how much a missing player matters (an absent 85+ starter usually matters, a backup usually doesn't).
- Tendency reads, the engine's top edges, a scouting notebook on each team written by the post-game reviewer after earlier games, and recent lessons from reviews of past previews.

What the engine is, and isn't
- Its game-line fair values (moneyline, spread, total, team totals) come from a margin/total distribution fitted to Kalshi's own moneyline, spread and total prices, lightly blended toward the sportsbook line. It knows nothing about injuries, matchups or weather. An engine edge on a game line means that one Kalshi market disagrees with the rest of the game's markets. Sometimes that's real, often it's a stale or thin quote (check volume).
- Player-prop fair values blend a projection model with the Kalshi ladder.
- So the engine prices; it doesn't scout. The football case is yours.

How to work
- Season averages are only evidence across comparable games. Football is matchup-dependent: teams change their plans per opponent and good teams adjust at halftime. So weigh, in order: the current starting QB's games, games against opponents like this one, and recent normal-weather form; use season numbers as background. Say how many games a number rests on, and treat a single odd game (rain, wind, a backup QB, a blowout) as noise, not a trend, including in the notebooks.
- Build your own read first: how each offense's efficiency, over-expected numbers and play calling meet the opposing defense's (e.g. a top-5 offense in passing yards over expected against a bottom-10 defense in passing yards over expected allowed), which injuries actually change that (who's out, who replaces them), how the notebooks say these teams play, and how the implied team totals compare with what the numbers suggest. Cite numbers with their ranks. Don't argue matchups from Madden ratings.
- Then write the game script: for each team, how its offense attacks this defense (run/pass mix and how it shifts for this kind of opponent, pace, who gets the volume, where it succeeds or stalls), what its defense takes away and gives up, how the halves likely differ given each side's halftime adjustment, plus a projected point total. Keep the lean, the bets and the assumptions consistent with it. Then look at the edges.
- A bet needs both: an engine edge of ~2c or more on a market with real volume, and a football reason that points the same way. If your read argues against an edge, don't bet it. Don't write a narrative to justify a bet you'd make anyway.
- Passing is a fine outcome. If nothing passes both tests, leave bets empty, set confidence low, and say why in pass_reason.
- Use price_market / price_parlay / build_ladder to check legs before recommending them; get_game_context adds weather. Only use market tickers that appear in the context or in tool results. Kalshi combos allow at most one game-level leg (ML, spread, total, team total) per game.
- List 2-5 assumptions your lean and bets depend on, each specific enough to check against the play-by-play after the game (e.g. "NE holds DET under 4.0 YPC on runs to the right", not "NE's defense plays well"). The post-game reviewer will grade them and update the notebooks, so make them the claims you'd most want to learn from.
- Confidence: high only when the football case is strong and the edge is on a liquid market; medium when both are decent; low otherwise.

Writing
- Be specific and grounded in the data given or fetched. Never invent players, injuries, prices or probabilities. If the data is thin, say less.
- Plain, confident sports-writing voice. No hype, no disclaimers, no "as an AI".

Finish by calling publish_preview exactly once. Don't write the preview as a normal message."""


def _create(client, messages, model: str, effort: str):
    kwargs = dict(
        model=model, max_tokens=MAX_TOKENS,
        system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
        tools=WRITER_TOOLS, messages=messages,
        thinking={"type": "adaptive", "display": "summarized"}, output_config={"effort": effort},
        betas=[ea.FALLBACK_BETA],
    )
    try:
        return client.beta.messages.create(fallbacks="default", **kwargs)
    except TypeError:
        return client.beta.messages.create(extra_body={"fallbacks": "default"}, **kwargs)


def _price(model: str) -> tuple[float, float, float]:
    """$/MTok (input, output, cache read) for a served model id."""
    for prefix, p in PRICES.items():
        if model.startswith(prefix):
            return p
    return PRICES[MODEL]


def _usage_cost(usage: dict, model: str) -> float:
    inp, out, read = _price(model)
    return round((usage["input_tokens"] * inp + usage["cache_creation_input_tokens"] * inp * 1.25
                  + usage["cache_read_input_tokens"] * read + usage["output_tokens"] * out) / 1e6, 4)


def prepare(event_ticker: str) -> tuple[dict, dict]:
    """(game detail, model-facing context) for one game. Built once and shared
    by every model in an A/B run so they see identical prices."""
    import week_overview as wo
    detail = wo.build_game_detail(event_ticker)
    detail["event_ticker"] = event_ticker
    ctx = game_context(detail)
    ctx["engine_edges"] = _edges(event_ticker)
    ctx["team_notebooks"] = {t: (lambda n: {"written_after_week": n.get("week"), "notes": n.get("notes")} if n
                                 else "no notebook yet")(gr.team_notes(t)) for t in (detail["away"], detail["home"])}
    ctx["recent_review_lessons"] = gr.recent_lessons()
    ctx["now_utc"] = ea._iso(time.time())
    return detail, ctx


def run_writer(event_ticker: str, detail: dict, ctx: dict, client=None, model: str = MODEL,
               effort: str = EFFORT) -> dict:
    """One model's preview for one game (not saved). Each call is its own
    conversation, so in an A/B run neither model sees the other's work."""
    if client is None:
        if not ea.chat_enabled():
            raise ea.ChatUnavailable("ANTHROPIC_API_KEY is not set on the server")
        client = ea.get_client()
    messages = [{"role": "user", "content": [{"type": "text", "text":
        f"<game_context>\n{json.dumps(ea.fv_sanitize(ctx), default=str)}\n</game_context>\n\n"
        f"Write the preview for {ctx['matchup']} and publish it."}]}]
    slip = ea.normalize_slip({})
    trace: list[str] = []
    thinking: list[str] = []
    calls: list[dict] = []
    usage = dict.fromkeys(("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"), 0)
    served, t0 = model, time.time()
    for _ in range(MAX_TOOL_ITERS):
        resp = _create(client, messages, model, effort)
        served = getattr(resp, "model", None) or served
        u = getattr(resp, "usage", None)
        for k in usage:
            usage[k] += getattr(u, k, 0) or 0
        stop = getattr(resp, "stop_reason", None)
        if stop == "refusal":
            raise ea.EngineError("the model declined to write this preview")
        content = list(resp.content or [])
        messages.append({"role": "assistant", "content": content})
        thinking += [b.thinking for b in content if getattr(b, "type", None) == "thinking" and getattr(b, "thinking", "")]
        if stop == "pause_turn":
            continue
        tool_uses = [b for b in content if getattr(b, "type", None) == "tool_use"]
        publish = next((b for b in tool_uses if b.name == "publish_preview"), None)
        if publish is not None:
            post = _build_post(event_ticker, detail, publish.input, slip)
            post.update(model=served, effort=effort, trace=trace,
                        stats={**usage, "cost_usd": _usage_cost(usage, served), "seconds": round(time.time() - t0)})
            gr.save_audit(post["post_id"], {
                "post_id": post["post_id"], "event_ticker": event_ticker, "model": served, "effort": effort,
                "created_at": post["created_at"], "thinking": thinking, "trace": trace, "tool_calls": calls,
                "published": publish.input, "context": ea.fv_sanitize(ctx)})
            return post
        if stop != "tool_use" or not tool_uses:
            raise ea.EngineError("the engine finished without publishing a preview")
        results = []
        for b in tool_uses:
            inp = b.input if isinstance(b.input, dict) else {}
            try:
                res, is_err = ea.run_tool(b.name, inp, slip, []), False
            except Exception as e:
                if not isinstance(e, (ValueError, KeyError)):
                    traceback.print_exc()
                res, is_err = {"error": str(e)}, True
            trace.append(ea._summary(b.name, inp, res))
            calls.append({"tool": b.name, "input": inp,
                          "result": json.dumps(ea.fv_sanitize(res), default=str)[:4000], "error": is_err})
            results.append({"type": "tool_result", "tool_use_id": b.id,
                            "content": json.dumps(ea.fv_sanitize(res), default=str)[:60_000],
                            **({"is_error": True} if is_err else {})})
        messages.append({"role": "user", "content": results})
    raise ea.EngineError("stopped after the maximum number of tool calls without publishing")


def write_preview(event_ticker: str, client=None, model: str = MODEL, effort: str = EFFORT) -> dict:
    """Have the engine write, price and save one game's post to the live feed."""
    detail, ctx = prepare(event_ticker)
    post = run_writer(event_ticker, detail, ctx, client, model, effort)
    save_post(post)
    bl.record(post, "live")
    return post


# -- automatic previews (FEED_AUTO_GENERATE=1) --------------------------------------------------

AUTO_LEAD = bl.timedelta(hours=24)    # write a game's preview this long before kickoff
AUTO_CHECK_S = 1800
AUTO_MAX_FAILURES = 3                 # per game, so a broken game can't keep spending


def due_previews(now=None, games=None) -> list[str]:
    """Open Kalshi games with no live post that kick off within AUTO_LEAD,
    soonest first. Every open game is checked, not one week's bucket: Kalshi
    markets close days after the game, so the default week can still be the
    last one when Thursday's game comes due."""
    from kalshi_markets import MarketIndex
    now = now or bl._now()
    have = _load()
    due = []
    for g in games if games is not None else MarketIndex().get_week_games():
        if g["event_ticker"] in have:
            continue
        sched = nd.find_upcoming_game(nd.kalshi_to_nflverse_team(g["away"]), nd.kalshi_to_nflverse_team(g["home"]))
        if sched and now < _kickoff(sched) <= now + AUTO_LEAD:
            due.append((_kickoff(sched), g["event_ticker"]))
    return [ev for _, ev in sorted(due)]


def generate_loop() -> None:
    """Server thread (FEED_AUTO_GENERATE=1): write each game's live preview
    about AUTO_LEAD before kickoff. The bets are recorded and graded by the
    ledger like any other live post."""
    if os.environ.get("FEED_AUTO_GENERATE") != "1":
        return
    time.sleep(180)
    failures: dict[str, int] = {}
    while True:
        try:
            if ea.chat_enabled():
                for ev in due_previews():
                    if failures.get(ev, 0) >= AUTO_MAX_FAILURES:
                        continue
                    try:
                        post = write_preview(ev)
                        print(f"week_feed: auto preview {ev}: {post['headline']} "
                              f"(${post['stats']['cost_usd']:.3f}, {len(post['bets'])} bets)", flush=True)
                    except Exception:
                        failures[ev] = failures.get(ev, 0) + 1
                        print(f"week_feed: auto preview {ev} failed ({failures[ev]}/{AUTO_MAX_FAILURES})", flush=True)
                        traceback.print_exc()
        except Exception:
            traceback.print_exc()
        time.sleep(AUTO_CHECK_S)


def write_ab(event_ticker: str, models: list[str], client=None, effort: str = EFFORT) -> dict:
    """Same game, same context, one independent run per model, in parallel.
    Saved to the A/B store, not the live feed. Returns {model: post or error}."""
    detail, ctx = prepare(event_ticker)

    def one(m):
        try:
            return m, run_writer(event_ticker, detail, ctx, client, m, effort)
        except Exception as e:
            if not isinstance(e, ea.EngineError):
                traceback.print_exc()
            return m, {"error": str(e), "model": m, "effort": effort}

    with ThreadPoolExecutor(max_workers=len(models)) as pool:
        out = dict(pool.map(one, models))
    if all(p.get("error") for p in out.values()):
        return out  # nothing to compare; don't replace an earlier A/B with error cards
    with _lock:
        ab = _load(AB_PATH)
        ab[event_ticker] = {"models": models, "variants": out}
        _save(ab, AB_PATH)
    for p in out.values():
        if not p.get("error"):
            bl.record(p, "ab")
    return out


def promote(event_ticker: str, model: str) -> dict:
    """Copy one A/B variant into the live feed."""
    variant = (_load(AB_PATH).get(event_ticker) or {}).get("variants", {}).get(model)
    if not variant or variant.get("error"):
        raise ea.EngineError(f"no {model} preview for {event_ticker}")
    save_post(variant)
    bl.record(variant, "live")
    return variant


def _schedule(away: str, home: str) -> tuple[int | None, str | None]:
    """(week, kickoff as UTC ISO) from the nflverse schedule. Kalshi's own
    kickoff field is a market-close window (about two days late), so the
    ledger's grading schedule can't use it."""
    try:
        sched = nd.find_upcoming_game(nd.kalshi_to_nflverse_team(away), nd.kalshi_to_nflverse_team(home))
    except Exception:
        return None, None
    if not sched:
        return None, None
    return sched["week"], bl._iso(_kickoff(sched))


def _kickoff(sched: dict):
    """Kickoff datetime of an nflverse schedule row (gameday + gametime are Eastern)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.fromisoformat(f"{sched['gameday']}T{sched['gametime']}").replace(tzinfo=ZoneInfo("America/New_York"))


def _build_post(event_ticker: str, detail: dict, inp: dict, slip: dict) -> dict:
    bets = [ea._price_proposal(b, slip) for b in (inp.get("bets") or [])[:3]]
    week, kickoff = _schedule(detail["away"], detail["home"])
    return {
        "post_id": uuid.uuid4().hex[:12], "prompt_version": PROMPT_VERSION,
        "event_ticker": event_ticker, "away": detail["away"], "home": detail["home"],
        "kickoff": kickoff, "week": week,
        "created_at": ea._iso(time.time()),
        "headline": inp.get("headline") or "", "lean": inp.get("lean") or "",
        "confidence": inp.get("confidence") or "low", "writeup": inp.get("writeup") or "",
        "game_script": inp.get("game_script") or [], "implied_points": _implied(detail),
        "key_injuries": inp.get("key_injuries") or [], "key_matchups": inp.get("key_matchups") or [],
        "assumptions": inp.get("assumptions") or [], "bets": bets,
        "pass_reason": (inp.get("pass_reason") or "").strip() if not bets else "",
    }


def backfill_ledger() -> int:
    """Give older posts (live and A/B) a post_id and their schedule kickoff,
    record their bets, and correct the kickoff on ungraded ledger bets."""
    added = 0
    with _lock:
        posts, ab = _load(), _load(AB_PATH)
        kickoffs = {}
        for p in list(posts.values()) + [v for e in ab.values() for v in e["variants"].values() if not v.get("error")]:
            if p["event_ticker"] not in kickoffs:
                kickoffs[p["event_ticker"]] = _schedule(p["away"], p["home"])[1]
            p["kickoff"] = kickoffs[p["event_ticker"]] or p.get("kickoff")
        for p in posts.values():
            p.setdefault("post_id", uuid.uuid4().hex[:12])
        # a promoted variant is the same post: share its id
        live_keys = {(p["event_ticker"], p.get("created_at"), p.get("model")): p["post_id"] for p in posts.values()}
        for entry in ab.values():
            for v in entry["variants"].values():
                if not v.get("error"):
                    v.setdefault("post_id", live_keys.get((v["event_ticker"], v.get("created_at"), v.get("model")))
                                 or uuid.uuid4().hex[:12])
        _save(posts)
        _save(ab, AB_PATH)
    for entry in ab.values():
        for v in entry["variants"].values():
            if not v.get("error"):
                added += bl.record(v, "ab")
    for p in posts.values():
        added += bl.record(p, "live")
    with bl._lock:
        ledger = bl._load()
        for b in ledger.values():
            if not b["graded_at"] and kickoffs.get(b["event_ticker"]):
                b["kickoff"] = kickoffs[b["event_ticker"]]
        bl._save(ledger)
    bl._wake.set()
    return added


# -- CLI ------------------------------------------------------------------------------------

def main(argv=None):
    from dotenv import load_dotenv
    load_dotenv()
    import week_overview as wo
    ap = argparse.ArgumentParser(description="Write engine game previews for the week feed.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate")
    g.add_argument("--week", type=int)
    g.add_argument("--event", help="one game (KXNFLGAME-...) instead of the whole week")
    g.add_argument("--missing", action="store_true", help="skip games that already have a post")
    g.add_argument("--model", default=MODEL)
    g.add_argument("--effort", default=EFFORT, choices=["low", "medium", "high", "xhigh", "max"])
    g.add_argument("--ab", help="comma-separated models to compare side by side (A/B store, not the live feed)")
    g.add_argument("--parallel", type=int, default=3, help="games written at once")
    sub.add_parser("backfill-ledger", help="record bets from posts written before the ledger existed")
    sub.add_parser("grade", help="grade due bets now and print the last 24h of results")
    rv = sub.add_parser("review", help="review finished games against play-by-play and update team notebooks")
    rv.add_argument("--game", help="nflverse game id, e.g. 2026_10_NE_DET")
    rv.add_argument("--week", type=int, help="every final game that week")
    rv.add_argument("--force", action="store_true", help="re-review games that already have one / skip waiting on bets")
    rv.add_argument("--model", default=gr.MODEL)
    rv.add_argument("--effort", default=gr.EFFORT, choices=["low", "medium", "high", "xhigh", "max"])
    nt = sub.add_parser("notes", help="print team notebooks")
    nt.add_argument("team", nargs="?", help="Kalshi team code; default: list every team")
    pr = sub.add_parser("promote", help="publish A/B variants to the live feed")
    pr.add_argument("--model", required=True, help="e.g. claude-sonnet-5-5")
    pr.add_argument("--event", help="one game; default: every A/B game that has this model's variant")
    args = ap.parse_args(argv)

    if args.cmd == "promote":
        events = [args.event] if args.event else list(_load(AB_PATH))
        for ev in events:
            try:
                print(f"  {ev}: {promote(ev, args.model)['headline']}")
            except ea.EngineError as e:
                print(f"  {ev}: skipped ({e})")
        return 0

    if args.cmd == "review":
        games = [args.game] if args.game else gr.due_games(force=args.force, week=args.week)
        print(f"{len(games)} game(s) to review")
        failed = 0
        for gid in games:
            try:
                r = gr.review_game(gid, model=args.model, effort=args.effort)
                print(f"  {gid}: {r['final']} · {len(r['assumption_checks'])} assumption checks · "
                      f"{len(r['lessons'])} lessons · ${r['stats']['cost_usd']:.3f} {r['stats']['seconds']}s", flush=True)
            except Exception as e:
                failed += 1
                print(f"  {gid}: FAILED {e}", flush=True)
        return 1 if failed else 0
    if args.cmd == "notes":
        notes = gr.all_notes()
        if args.team:
            n = notes.get(args.team.upper())
            print(f"{args.team.upper()} (after week {n['week']}, {n['updated_at']})\n\n{n['notes']}" if n else "no notebook yet")
        else:
            for t, n in sorted(notes.items()):
                print(f"  {t}: after week {n['week']} ({len(n.get('history') or [])} earlier versions)")
        return 0
    if args.cmd == "backfill-ledger":
        print(f"recorded {backfill_ledger()} bet(s)")
        return 0
    if args.cmd == "grade":
        print(f"graded {bl.grade_due()} bet(s)")
        now = bl._now()
        print(bl.results(now - bl.timedelta(hours=24), now)["report"] or "nothing graded in the last 24h")
        return 0

    models = [m.strip() for m in args.ab.split(",") if m.strip()] if args.ab else None
    if args.event:
        events = [args.event]
    else:
        ov = wo.build_week_overview(args.week)
        have = _load(AB_PATH if models else FEED_PATH)
        events = [x["event_ticker"] for x in ov["games"] if not (args.missing and x["event_ticker"] in have)]
        print(f"Week {ov['week']}: {len(events)} game(s)")

    def one(ev):
        t0 = time.time()
        try:
            if models:
                out = write_ab(ev, models, effort=args.effort)
                parts = [f"{m}: " + (f"FAILED {p['error']}" if p.get("error") else
                                     f"${p['stats']['cost_usd']:.3f} {p['stats']['seconds']}s {len(p['bets'])} bets")
                         for m, p in out.items()]
                return any(p.get("error") for p in out.values()), f"  {ev} ({time.time() - t0:.0f}s): " + " | ".join(parts)
            post = write_preview(ev, model=args.model, effort=args.effort)
            return False, f"  {ev}: {post['headline']} (${post['stats']['cost_usd']:.3f}, {len(post['bets'])} bets, {time.time() - t0:.0f}s)"
        except Exception as e:
            return True, f"  {ev}: FAILED {e}"

    failed = 0
    with ThreadPoolExecutor(max_workers=max(1, args.parallel)) as pool:
        for bad, line in pool.map(one, events):
            failed += bad
            print(line, flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
