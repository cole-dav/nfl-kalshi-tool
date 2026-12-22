# NFL Player Research Tool

Local tool for researching NFL players against your Kalshi positions: related
markets, opponent defense, team context, game environment, matchup history,
and correlation flags between props.

## Setup

```
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Put your Kalshi RSA private key at `keys/kalshi_private_key.pem` (gitignored,
already `chmod 600`).

## Run

```
export KALSHI_API_KEY_ID="your-key-id"
export KALSHI_PRIVATE_KEY_PATH="./keys/kalshi_private_key.pem"
python3 server.py 8765
```

Open http://127.0.0.1:8765 and search a player.

## Files

- `kalshi_book.py` -- RSA-PSS request signing, balance/positions, scenario P&L.
- `kalshi_markets.py` -- NFL market discovery: weekly/season player-prop
  series, team/game series, ticker parsing, structured_targets (player/team
  UUID) resolution.
- `nflverse_data.py` -- cached nflreadpy loaders + derived metrics (defense
  EPA/dropback, pressure rates, pace, target share, injuries, matchup history).
  Local parquet cache in `cache/`, refreshed every 6h.
- `team_tendencies.py` -- NFL Savant-style team tendencies from pbp (3-and-out,
  red-zone TD%, 1Q/1H/2H scoring, neutral pass rate/PROE, pass rate when up or
  down 8+, pace, where each defense forces targets/runs) with league ranks, plus
  a rule-based game-script read per matchup using Kalshi spread/total. Shown on
  the game page under TENDENCIES & SCRIPT. Coverage shells/man-zone come from
  nflverse participation, which is only published for completed seasons, so
  they're last season's.
- `weather.py` -- Open-Meteo forecast lookup for the game's stadium.
- `player_research.py` -- ties it all together into one JSON payload per player.
- `bdb_tracking.py` + `viz_lab.py` + `static/lab.js` -- Viz Lab (flask icon on
  the rail): All-22 tracking replays from the public Big Data Bowl sample
  (one 2017 game, downloaded to `data/bdb/` on first use), Next Gen Stats
  leaderboards, pre-snap tells and route trees. What's built vs. blocked:
  `docs/viz-lab.md`.
- `combo.py` -- combo (parlay) builder backend: leg validation against Kalshi's
  multivariate collections, independent pricing, RFQ quotes.
- `server.py` + `static/index.html` -- stdlib HTTP server + single-page UI.
- `data/stadiums.json` -- stadium lat/lon/roof (hardcoded reference data).
- `data/coordinators.json` -- **manually maintained** DC names; nflverse and
  Kalshi have no structured feed for this, so it starts empty. Fill in `dc`
  per team yourself as staffs change.

## Combo builder (Correlation tab)

Book & Risk -> Correlation is an interactive parlay builder. Rows are the
searched player's lines, columns are the teammate / team-total lines the
correlation rules link them to (blue = QB <-> pass-catcher, amber = team
total). Click a row or column to add it to the slip; flip YES/NO and step
the line with the arrows. The slip shows running independent odds and units
per leg.

Every change is checked server-side (`POST /api/combo/validate`, public data
only) against Kalshi's combo rules:

- the stat must be offered in a combo collection (pass attempts/completions,
  rush attempts and longest-play props are not);
- game-level markets (moneyline, spread, totals, team total) allow 1 leg per
  game; player props are uncapped;
- at least 2 legs; no contradictory lines on the same player stat.

**GET KALSHI QUOTE** creates the combo market and sends an RFQ sized to your
stake; maker quotes stream in for ~45s. "vs INDEP." compares the quote to
multiplying the legs together (above 0 = Kalshi prices in correlation and/or
margin). Quotes are maker *bids*, so the displayed YES cost is `1 - no_bid`.

Accepting a quote places a real trade and is **off by default**. To enable
the ACCEPT button, start the server with `KALSHI_ENABLE_COMBO_ACCEPT=1`.
Verify the side semantics with a small stake first -- Kalshi's docs don't
spell out `accepted_side` precisely.

## Bet recommendation engine

A fair-value engine behind the Bet Builder drawer. It has four backend modules:

- `fair_value.py` fits one margin distribution and one total distribution per game.
  - Shape: a normal curve reweighted by "key numbers" (how often a final margin of 3, 7, 10 or 14 actually happens), learned from nflverse results against the closing line for 2019-2025.
  - Center: a weighted least-squares fit to the Kalshi moneyline and every spread (or total) strike, blended 15% toward the nflverse line.
  - Team totals come from `(T ± M) / 2`.
  - It also flags hard ladder arbs: nested strikes (e.g. -3.5 bid above the ML ask), disjoint spreads whose bids sum past $1, and both moneylines asking under $1.
- `prop_ml.py` is the trained projection for players with a real role: one regression per prop type, fitted on 2019+ player-games, plus a fitted spread. See "Trained prop model" below.
- `prop_model.py` turns projections into prices. For players the trained model doesn't cover, it uses a hand-set formula:
  - Projection: a recency-weighted baseline multiplied by adjustments for opponent defense, implied team points, opponent pace, game script (`team_tendencies`), wind and injury status.
  - Distributions: lognormal for yards (plus a zero mass), negative binomial for counts, and Poisson for TDs (TD share × implied team TDs).
  - The final location is a blend: at most 35% model and at least 65% the location fitted to the Kalshi ladder. The model weight shrinks when the player has few games.
- `scenario_sim.py` runs a seeded Monte Carlo of 20k sims per game.
  - It draws margin and total, then team points, then player stats through a Gaussian copula. Pass volume rises when a team trails; rush volume rises when it leads.
  - Uses: correlated parlay prices, "what if" scenarios, and same-team ladders with P&L by margin bucket.
- `engine_agent.py` serves slate-wide edges, and the Claude chat that drives the tools above.

The chat needs `ANTHROPIC_API_KEY` (see `.env.example`). Without a key, `/api/engine/chat` returns 503 and everything else keeps working.

| Route | Purpose |
|---|---|
| `GET /api/engine/status` | `{chat_enabled, model}` |
| `GET /api/engine/edges?event=&min_edge=0.03&kind=game\|prop\|all` | ranked edges plus arbs; `min_edge=-1` lists every market |
| `POST /api/engine/price` | `{legs, scenario?}` → joint (correlated) vs independent fair, parlay cost |
| `POST /api/engine/scenario` | `{event, constraints}` → every market re-priced under the view |
| `POST /api/engine/ladder` | `{event, team, family, strikes, stakes?}` → stack of singles with an outcome table; strike 0 = ML |
| `POST /api/engine/chat` | `{conversation_id?, message, slip}` → reply, proposals, tool trace |

Run the tests with `python -m pytest tests`. They are offline, using synthetic markets and a mocked Anthropic client.

Caveats:
- Edges exclude Kalshi fees (~0.07·p·(1−p) per contract).
- Game lines are mostly market consensus, so game "edges" are small by design.
- Prop probabilities are calibrated against results, but have not been tested against Kalshi prices. Beating the old model is not the same as beating the market.
- Games already in progress are skipped (the model is pregame only).

## Trade Desk (`/desk`)

A journal and performance page for real bets. It never places, changes or
cancels orders.

- `desk_config.py`: every limit (stake, game cap, gambling bucket, minimum edge).
- `desk_calc.py`: fees, edge, sizing, rule checks and statistics; no I/O.
- `trade_desk.py` + `static/desk.js`: Kalshi realized-P&L import (`.csv` or its
  `.zip`), the report and the page.
- `desk_tickets.py` + `static/desk_ticket.js`: bet tickets. The server returns no
  price until a probability is locked, and re-runs every rule when a ticket is saved.
- `desk_orders.py`: the one place an order would be submitted. Only a manual
  version (copy and paste) exists.
- `desk_closes.py`: closing prices, the last bid/ask before the scheduled kickoff
  from Kalshi's 1-minute candlesticks. A background thread fills them in after an
  import. No quote means missing; bets made after kickoff are left out.
- `desk_sync.py`: read-only fills and positions from Kalshi. Localhost only, with
  `KALSHI_DEFAULT_LOGIN=1` and an env key whose only scope is read; it refuses others.
- Data lives in `data/desk/desk.sqlite3` (gitignored, in the nightly backup;
  `DESK_DB_PATH` overrides it). Re-importing an overlapping export adds only new rows.
- There is no login: anyone who opens `/desk` can read, import and edit tickets. The rail
  button only appears in browsers that have opened `/desk`, or on localhost.

## Trained prop model

`tools/train_props.py` scores the models walk-forward (each season predicted only from earlier ones), refits on everything, and writes `data/models/props_v1.json`. The server needs no extra packages; training needs `requirements-train.txt`.

```
pip install -r requirements-train.txt
python tools/train_props.py            # score + write weights (~1-3 min once data is cached)
python tools/train_props.py --score    # score only
```

Rerun it weekly in season, then commit the JSON and deploy. `PROP_MODEL=legacy` in `.env` switches back to the hand-set formula.

Results on 2023 through 2026 Week 15 (about 58k player-props), against a point-in-time replay of the old formula, both without any Kalshi blend:

| | Old formula | Trained |
|---|---|---|
| Log loss (lower is better) | 0.476 | 0.433 |
| Brier score (lower is better) | 0.151 | 0.141 |
| Average calibration error | 4.4 pts | 0.4 pts |
| When it said 90%+, how often it hit | 87% | 95% |

Game lines were tested too: adding team-efficiency stats to the closing spread did not improve on the spread alone, so `fair_value.py` stays market-based.

## Video (YouTube embeds)

`video_index.py` indexes YouTube playlists and matches each video to an
nflverse game or player-game; nothing is downloaded or re-hosted, the UI only
embeds YouTube's own player (or links out).

- **Team-logo hover** (every logo on the site): the team's season, newest game
  first, with the official NFL game highlights for each played game.
- **Game Log / vs-opponent tables**: a VIDEO column per game -- the player's
  own cut-up first (`EVERY PLAY` / `EVERY RUN` / `EVERY TARGET` / `BEST PLAYS`),
  then `GAME` highlights.

Sources (fan channels can have uploads taken down at any time):

| Channel | What | Coverage | Plays on the site? |
|---|---|---|---|
| NFL | game highlights, "best plays" per player | every game, standout players | no -- opens YouTube |
| STACKED Fantasy | "Every Touch" / "Every Dropback" film per player | ~100-180 offensive players a week | no -- NFL Content ID blocks it |
| Curtain Call Replays | "Every Play / Run / Target" per player | ~15-30 players a week | yes |
| Hall Highlights | per-player highlights, some "Every Target" | ~20-40 players a week, incl. defense | yes |

Whether a video plays off YouTube is up to the rights holder and only shows up
in the player, so `SOURCE_EMBEDS` in `video_index.py` records what was checked
per channel, and the page also swaps any embed the player refuses for a
"Watch on YouTube" link (remembered per browser). The game log shows the
fullest cut-up that plays here, plus a fuller link-only one (usually STACKED's
every-touch film) when there is one, then the game highlights.

Set `YOUTUBE_API_KEY` in `.env` for complete playlist listings through the
YouTube Data API (well inside the free quota). Without it the public channel
pages are read, which only list a channel's newest ~30 playlists -- everything
seen is kept in `cache/videos_<season>.json`, so a server left running keeps
every week, but a fresh cache late in the season can miss early weeks. Only the
current season is indexed.

## Serving publicly

Visitor traffic never fans out to upstream sources:

- `snapshots.py`: every public GET (`/api/week`, `/api/game`, `/api/player`, `/api/engine/edges`, `/api/player_volume`, `/api/players`, `/api/gamelog`, `/api/videos/team`, `/api/injury_news`) reads a shared payload.
  - It is rebuilt at most once per TTL (30s for odds pages, 5 min for volume, 30-60 min for news, game logs and videos).
  - Stale payloads keep being served while one background rebuild runs, and the last good payload survives upstream failures.
  - A refresher thread rebuilds the current week and the volume ranking every 30s.
  - A warmer thread prebuilds every game page and every player with Kalshi props this week (~300 pages).
    - It works one game at a time, so that game's markets are fetched once for all its players: ~3 Kalshi requests per player instead of ~22.
    - A full pass takes about 7 minutes; pages older than 4 minutes are rebuilt on the next pass.
  - Snapshots are saved to `cache/snapshots/` and reloaded at startup (if under 6h old), so a restart doesn't start cold.
  - A response past its 30s lifetime carries `X-Snapshot-Age` and a 5s CDN lifetime; the player page refetches once or twice, 8s apart, to swap in the rebuilt copy.
- `kalshi_book.py`: all outbound Kalshi requests share one throttle (`KALSHI_MAX_RPS`, default 8).
  - Identical concurrent cache misses make one request.
  - 404s are cached too (prop series with no event for a game), so builds don't re-ask for markets that don't exist.
  - Only public market-data paths are cached. `/portfolio` and `/communications` are per-user and never cached.
- Cache-Control headers:
  - Anonymous payloads are `public, s-maxage=...`.
  - Anything session-scoped, and every error, is `private, no-store`.
  - When logged in, the UI asks for `/api/player?...&acct=1`, so the CDN never serves the anonymous copy in place of one with positions.
- Engine chat spends the operator's Anthropic key. Tunneled visitors get a 403 unless `ENGINE_CHAT_PUBLIC=1`; then it is capped at `ENGINE_CHAT_DAILY_LIMIT` messages per IP per day.

Cloudflare does not cache JSON by default. To let the edge answer most API traffic, add a Cache Rule:
- Match: hostname is yours and URI path starts with `/api/`.
- Set "Eligible for cache".
- Edge TTL: "Use cache-control header if present".

## Odds history

`odds_history.py` records Kalshi prices over time so the UI can show line
movement. It adds no Kalshi requests:

- `kalshi_book` calls a listener on every fresh public market-data fetch. It skips cache hits, 404s, `/portfolio` and `/communications`.
- The listener pulls bid/ask/last/volume/OI for every active market in the payload and queues it.
- One writer thread stores it in SQLite (`history/odds.sqlite3`, WAL mode). `ODDS_DB_PATH` overrides the location.
- A tick is written only when bid, ask or last changed, plus a heartbeat every 15 min (`ODDS_HEARTBEAT_SECONDS`).
- Prices are integer cents. "Mid" uses the same rule as `implied_prob_yes`: the midpoint, or the last trade when the book is empty.

Granularity depends on how often the app itself fetches a market:
- core game lines: ~30s (slate refresher);
- props: one slate warmer pass, ~7 min;
- more often for pages visitors open.

A move between two fetches shows up as one step. "Open" means the first price this server recorded, not Kalshi's listing price.

Size, measured on a Sunday with games live:
- ~800 ticks/min across ~6,700 markets, at ~26 bytes per tick on disk.
- Markets cost ~200 bytes each, including the ticker index.
- Live game windows: ~1.2M ticks/day, ~30 MB/day.
- Quiet days are mostly heartbeats: ~7k markets × 96/day ≈ 0.7M ticks, ~17 MB/day.
- Expect roughly 100-150 MB per week. Nothing is pruned yet; delete the file to start over.

| Route | Purpose |
|---|---|
| `GET /api/history?ticker=A,B&hours=48` | up to 20 tickers, 1h-14d; points `[ts, mid, bid, ask]`, downsampled to ≤200 |
| `GET /api/movers?hours=24&kind=all\|game\|prop&limit=50` | largest mid moves among this week's games, with matchup labels and a sparkline |

Both endpoints are snapshot-cached for 60s with public cache headers.

The week, game and player payloads carry `line_moves` (`{ticker: {open, now, chg, chg_24h, since, spark}}`), computed once per build (~4 ms per player page). The UI uses it in these places:
- sparklines and change-since-open in the prop ladder, the Team/Game and Season tabs, game cards and the game header;
- a chart popover when any of those is clicked;
- the MOVERS rail view.

## Known data limitations

- **No man/zone coverage rate.** nflverse's free FTN charting release does
  not include the coverage-scheme field (that's in FTN's paid product). The
  opponent-defense section uses blitz rate + pass-rush count as the closest
  public proxy instead.
- **DC names are manual.** See `data/coordinators.json` above.
- Team code mapping: Kalshi uses `JAC`/`LAR`; nflverse uses `JAX`/`LA`.
  Handled in `nflverse_data.KALSHI_TO_NFLVERSE_TEAM`.

## v2 ideas (not built yet)

- Projection model (baseline x defense x pace x weather) shown against each
  line, per the original spec.
- Correlation flags currently only cover the searched player's own legs vs.
  their teammates/team total -- could extend to flag correlations on *any*
  held position, not just the player currently being viewed.
