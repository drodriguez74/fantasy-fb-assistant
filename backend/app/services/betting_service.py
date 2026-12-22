"""This week's betting board: player props and game lines priced against
the de-vigged market and (for player props) a Monte Carlo of Sleeper's
projected stat lines -- see betting_model.py for the method.

Data: The Odds API (odds_service) for DraftKings / FanDuel / Hard Rock Bet
prices (PrizePicks lines shown alongside player props); Sleeper's weekly
projections for each player's expected stat line. A prop with no matching
projection is skipped, never guessed at.
"""
import asyncio
import logging
import math
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from app.services import betting_model as bm
from app.services.betting_tracking import staked_keys, record_board
from app.services.espn_projections import fetch_espn_weekly_projections
from app.services import prizepicks_board
from app.services.espn_game_predictor import fetch_home_win_probs
from app.services import odds_service
from app.services.sleeper_service import sleeper_service
from app.services.weekly_projections import fetch_weekly_projections, normalize_name

logger = logging.getLogger(__name__)

MARKET_LABELS = {
    "player_pass_yds": "Passing yards",
    "player_rush_yds": "Rushing yards",
    "player_reception_yds": "Receiving yards",
    "player_receptions": "Receptions",
    "player_anytime_td": "Anytime TD",
    "player_pass_tds": "Passing TDs",
    "player_pass_attempts": "Pass attempts",
    "player_pass_completions": "Pass completions",
    "player_pass_interceptions": "Interceptions",
    "player_rush_attempts": "Rush attempts",
    "player_rush_rec_yds": "Rush + rec yards",
    "player_pass_rush_yds": "Pass + rush yards",
}
# Sleeper projected-stat key(s) behind each market's mean.
MARKET_STATS = {
    "player_pass_yds": ("pass_yd",),
    "player_rush_yds": ("rush_yd",),
    "player_reception_yds": ("rec_yd",),
    "player_receptions": ("rec",),
    "player_anytime_td": ("rush_td", "rec_td"),
    "player_pass_tds": ("pass_td",),
    "player_pass_attempts": ("pass_att",),
    "player_pass_completions": ("pass_cmp",),
    "player_pass_interceptions": ("pass_int",),
    "player_rush_attempts": ("rush_att",),
    "player_rush_rec_yds": ("rush_yd", "rec_yd"),
    "player_pass_rush_yds": ("pass_yd", "rush_yd"),
}
# The Odds API's key -> ours, where they differ (ours match user_entries.MARKETS).
ODDS_MARKET_KEYS = {"player_rush_reception_yds": "player_rush_rec_yds"}
BOOK_LABELS = {"draftkings": "DraftKings", "fanduel": "FanDuel", "hardrockbet": "Hard Rock Bet", "prizepicks": "PrizePicks",
               "betmgm": "BetMGM", "espnbet": "ESPN BET", "betrivers": "BetRivers", "ballybet": "Bally Bet"}


def my_books() -> Optional[frozenset]:
    """Books the user can bet at (settings.BETTING_MY_BOOKS), or None for all."""
    from app.core.config import settings
    raw = (settings.BETTING_MY_BOOKS or "").strip()
    return frozenset(b.strip().lower() for b in raw.split(",") if b.strip()) or None


def _playable(c: Dict[str, Any]) -> Dict[str, Any]:
    """A candidate at a book the user can't use keeps its price for reference
    but gets no units."""
    if c.get("playable", True):
        return c
    return {**c, "units": 0.0, "confidence": "none", "min_price": None}


def _best(cands: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The best offer the user can actually take (any book if none of theirs quotes it)."""
    return max(cands, key=lambda c: (c.get("playable", True), c["ev"]))

DISCLAIMER = (
    "For entertainment and research. These are model estimates, not guarantees -- markets are efficient "
    "and most edges are small. 1 unit = 1% of your bankroll; never bet more than you can afford to lose. "
    "Must be 21+ and in a state where sports betting is legal. Gambling problem? Call 1-800-GAMBLER."
)
METHOD = (
    "Player props: a Monte Carlo simulation of Sleeper's projected stat line, including uncertainty in "
    "the projection itself. Each week, projections for each stat are rescaled so the model agrees with the "
    "market on the typical prop -- edges come from players projected unusually far from their line. ESPN's "
    "projection must also confirm the edge, or the bet gets no units. Blended 30/70 with the de-vigged consensus "
    "of seven sportsbooks. A prop bet also needs your book's price to be fair or better on the books' own "
    "chance: the model can pick a side but can't override a bad price (those picks go to the watch list). "
    "Game lines: the market is the price; a bet exists only where a book is off the consensus. "
    "No units on anytime-TD longshots (under a 10% fair chance). Stakes are quarter-Kelly, capped at 3 units, and only when expected value is at least 3%."
)

_BOARD_TTL_SECONDS = 15 * 60
_pricing_context: Dict[str, Dict[str, Any]] = {}
_board_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_build_locks: Dict[str, asyncio.Lock] = {}


def _build_lock(name: str) -> asyncio.Lock:
    if name not in _build_locks:
        _build_locks[name] = asyncio.Lock()
    return _build_locks[name]


# ---------------------------------------------------------------------------
# Saved boards (stale-while-revalidate). A build takes ~20s locally and
# longer on Render's free CPU, and Render restarts wipe the memory cache, so
# every visit after a quiet spell waited for a full build (and sometimes
# timed out). The last built board per sport is saved in odds_cache (key
# "board:nfl" / "board:cfb"); the page gets it at once, and a stale one
# (older than _BOARD_TTL_SECONDS) triggers one background rebuild. The saved
# copy is only served, never fed back into _board_cache: logging an entry
# needs a real build's _pricing_context.
# ---------------------------------------------------------------------------
_saved: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_refreshing: set = set()


_CONNECTION_ERROR_TEXT = ("could not translate host name", "can't assign requested address",
                          "could not receive data from server", "ssl syscall error",
                          "server closed the connection", "connection refused", "timeout expired")


def _is_connection_error(e: Exception) -> bool:
    """A dropped or unreachable database, as opposed to a real SQL error."""
    if getattr(e, "connection_invalidated", False):
        return True
    text = str(getattr(e, "orig", None) or e).lower()
    return any(t in text for t in _CONNECTION_ERROR_TEXT)


async def _db_write_retry(fn, *args, tries: int = 3, wait: float = 15.0):
    """Run a tracking write in a thread, retrying a dropped connection.
    In weeks 8-9 the board-close builds ran right as the Mac woke, and the
    closing-line writes failed with "could not translate host name" / "Can't
    assign requested address" before the network was back, so those weeks
    lost their closing lines. Only connection errors are retried."""
    from sqlalchemy.exc import DBAPIError
    for attempt in range(tries):
        try:
            return await asyncio.to_thread(fn, *args)
        except DBAPIError as e:
            if attempt == tries - 1 or not _is_connection_error(e):
                raise
            logger.info("%s: connection error, retrying in %ss (%s)", getattr(fn, "__name__", fn), wait, type(e).__name__)
            await asyncio.sleep(wait)


async def _store_board(sport: str, board: Dict[str, Any]) -> None:
    if not board.get("available"):
        return
    _saved[sport] = (time.monotonic(), board)
    try:
        await asyncio.to_thread(odds_service._db_write, f"board:{sport}", board)
    except Exception as e:  # noqa: BLE001 - saving is an optimization
        logger.warning("Saving the %s board failed: %s", sport, type(e).__name__)


async def _refresh_in_background(sport: str) -> None:
    if sport in _refreshing:
        return
    _refreshing.add(sport)
    try:
        await (build_cfb_board(force=True) if sport == "cfb" else build_board(force=True))
    except Exception as e:  # noqa: BLE001
        logger.warning("Background %s board rebuild failed: %s", sport, e)
    finally:
        _refreshing.discard(sport)


async def serve_board(sport: str = "nfl", force: bool = False) -> Dict[str, Any]:
    """What GET /betting/board returns: a fresh board from memory, else the
    saved board right away (rebuilding in the background when it's older
    than _BOARD_TTL_SECONDS, flagged `refreshing`), else a build now."""
    builder = build_cfb_board if sport == "cfb" else build_board
    name = "cfb" if sport == "cfb" else "board"
    cached = _board_cache.get(name)
    if force or (cached and time.monotonic() - cached[0] < _BOARD_TTL_SECONDS):
        return await builder(force=force)
    saved = _saved.get(sport)
    age = time.monotonic() - saved[0] if saved else None
    if saved is None:
        stored = await asyncio.to_thread(odds_service._db_read, f"board:{sport}")
        if stored:
            age = (datetime.now(timezone.utc) - stored[0]).total_seconds()
            saved = (time.monotonic() - age, stored[1])
            _saved[sport] = saved
    if saved is None:
        return await builder()
    if age >= _BOARD_TTL_SECONDS:
        asyncio.create_task(_refresh_in_background(sport))
        return {**saved[1], "refreshing": True, "saved_age_minutes": round(age / 60)}
    return saved[1]
_PROP_CONCURRENCY = 4


def _team(name: Optional[str]) -> Optional[str]:
    return odds_service.TEAM_ABBR.get(name or "")


def _projection_index(rows: List[Dict[str, Any]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for r in rows:
        p = r.get("player") or {}
        name = normalize_name(f"{p.get('first_name', '')} {p.get('last_name', '')}")
        team = odds_service.normalize_team(r.get("team") or p.get("team"))
        if name and team:
            out[(name, team)] = r.get("stats") or {}
    return out


# Each player's zero-game chances, by normalized name, refreshed per board
# build: no catches (receiver markets; betting_model.zero_catch_prob) and no
# positive rushing yards (betting_model.zero_rush_prob).
_zero_catch: Dict[str, float] = {}
_zero_rush: Dict[str, float] = {}


# Each player's mean offensive snap share over his earlier games this season
# (Sleeper stats), by normalized name, refreshed per board build. Used only to
# keep part-time players out of most_likely (bm.MOST_LIKELY_MIN_SNAP).
_snap_share: Dict[str, float] = {}
# Each player's position (Sleeper), by normalized name, refreshed per board
# build: picks the measured same-player correlation group for an entry that
# holds two stats of one player (bm.same_player_correlation).
_positions: Dict[str, str] = {}


async def _lagged_snap_shares(season: int, week: int) -> Dict[str, float]:
    """{normalized name: mean off_snp / tm_off_snp over weeks before `week`},
    the props_dist_data.py definition. Cached a day in odds_cache: one Sleeper
    stats call per earlier week, reduced week by week to keep memory low."""
    key = f"snap_share:{season}:{week}"
    cached = await odds_service._cache_get(key, 24 * 3600)
    if cached is not None:
        return cached
    from app.services.betting_tracking import _sleeper_stats
    shares: Dict[str, List[float]] = {}
    for w in range(1, week):
        for (name, _), st in (await _sleeper_stats(season, w)).items():
            if st.get("tm_off_snp"):
                shares.setdefault(name, []).append(float(st.get("off_snp") or 0) / float(st["tm_off_snp"]))
    out = {name: round(sum(v) / len(v), 3) for name, v in shares.items()}
    await odds_service._cache_put(key, out)
    return out


def _p_zero(player: str, market: str) -> Optional[float]:
    if market in bm.ZERO_CATCH_MARKETS:
        return _zero_catch.get(normalize_name(player))
    if market == "player_rush_yds":
        return _zero_rush.get(normalize_name(player))
    return None


def _sim(market: str, mean: float, seed: str, player: str) -> np.ndarray:
    """simulate_stat with the player's zero-catch chance for receiver markets."""
    return bm.simulate_stat(market, mean, seed, p_zero=_p_zero(player, market))


def _projected_mean(stats: Dict[str, Any], market: str) -> Optional[float]:
    keys = MARKET_STATS[market]
    if not any(stats.get(k) is not None for k in keys):
        return None
    return float(sum(float(stats.get(k) or 0.0) for k in keys))


# ---------------------------------------------------------------------------
# Player props
# ---------------------------------------------------------------------------

def _group_offers(event: Dict[str, Any]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """{(player, market): {"books": {book: {point: {side: price}}}, "alt": the
    same for the books' alternate lines, "prizepicks": point}}"""
    grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for book in event.get("bookmakers") or []:
        bkey = book.get("key")
        for market in book.get("markets") or []:
            mkey = market.get("key") or ""
            alt = mkey.endswith(odds_service.ALT_SUFFIX)
            mkey = mkey[:-len(odds_service.ALT_SUFFIX)] if alt else mkey
            mkey = ODDS_MARKET_KEYS.get(mkey, mkey)
            if mkey not in MARKET_STATS:
                continue
            for o in market.get("outcomes") or []:
                player = o.get("description")
                if not player or o.get("price") is None:
                    continue
                g = grouped.setdefault((player, mkey), {"books": {}, "alt": {}, "prizepicks": None})
                if bkey == "prizepicks":
                    if o.get("point") is not None and not alt:
                        g["prizepicks"] = float(o["point"])
                    continue
                point = float(o["point"]) if o.get("point") is not None else None
                g["alt" if alt else "books"].setdefault(bkey, {}).setdefault(point, {})[o.get("name")] = float(o["price"])
    return grouped


def _fair_over(books: Dict[str, Any]) -> Dict[float, float]:
    """Market fair P(over) at each line, averaged across books quoting both sides there."""
    fair: Dict[float, float] = {}
    for point in {pt for pts in books.values() for pt in pts if pt is not None}:
        pairs = [pts[point] for pts in books.values() if point in pts and {"Over", "Under"} <= set(pts[point])]
        if pairs:
            fair[point] = bm.median(bm.devig_pair(s["Over"], s["Under"])[0] for s in pairs)
    return fair


def _overround(pts: Dict[Any, Dict[str, float]]) -> Optional[float]:
    """A book's typical two-way overround on its main lines for one prop."""
    sums = [bm.implied_prob(s["Over"]) + bm.implied_prob(s["Under"]) for s in pts.values()
            if {"Over", "Under"} <= set(s)]
    return bm.median(sums)


def _alt_fair_over(offers: Dict[str, Any]) -> Dict[float, float]:
    """The books' fair P(over) at each alternate line (2026-10-15). Two-sided
    quotes are de-vigged like main lines. Most alternate lines are Over only
    ("60+ yards"), so the Over's implied chance is divided by that book's
    main-line overround for the player (or the prop's median when the book
    has no main line). That likely leaves a little vig on long shots, where
    books charge more; graded PrizePicks legs are the check."""
    books, alt = offers.get("books") or {}, offers.get("alt") or {}
    fallback = bm.median(v for v in (_overround(pts) for pts in books.values()) if v) or 1.0
    by_point: Dict[float, List[float]] = {}
    for bkey, pts in alt.items():
        hold = _overround(books.get(bkey) or {}) or fallback
        for point, sides in pts.items():
            if point is None or "Over" not in sides:
                continue
            if "Under" in sides:
                p = bm.devig_pair(sides["Over"], sides["Under"])[0]
            else:
                p = bm.implied_prob(sides["Over"]) / max(hold, 1.0)
            by_point.setdefault(point, []).append(p)
    return {pt: min(0.99, max(0.01, bm.median(ps))) for pt, ps in by_point.items()}


def _pp_fair_over(offers: Dict[str, Any]) -> Dict[float, float]:
    """Fair P(over) for pricing PrizePicks lines: the main lines, plus the
    alternate lines where no main line sits."""
    return {**_alt_fair_over(offers), **_fair_over(offers["books"])}


def _poisson_mean(line: float, p_over: float) -> float:
    """lambda with P(Poisson(lambda) > line) = p_over (bisection)."""
    k = int(np.floor(line))
    lo, hi = 1e-4, 20.0
    for _ in range(40):
        mid = (lo + hi) / 2
        cdf = sum(np.exp(-mid) * mid ** i / math.factorial(i) for i in range(k + 1))
        lo, hi = (mid, hi) if 1 - cdf < p_over else (lo, mid)
    return (lo + hi) / 2


def _outlier_center(market: str, offers: Dict[str, Any], line: float) -> float:
    """What a projection is compared with in the stale-projection check: the
    market's line, or for POISSON_CENTER_MARKETS the rate it implies (an INT
    projection of 0.9 against Over 0.5 at 57% -- a 0.84 rate -- is in line)."""
    return market_center(market, offers) if market in bm.POISSON_CENTER_MARKETS else line


def _td_yes_prices(books: Dict[str, Any]) -> Dict[str, float]:
    return {b: pts[None]["Yes"] for b, pts in books.items() if None in pts and "Yes" in pts[None]}


def _td_implied(yes_prices: Dict[str, float]) -> Optional[float]:
    return bm.median(bm.implied_prob(p) for p in yes_prices.values())


def _td_market_prob(yes_prices: Dict[str, float], td_scale: Optional[float]) -> Optional[float]:
    p = _td_implied(yes_prices)
    return bm.td_fair_prob(p, td_scale) if p is not None else None


def market_center(market: str, offers: Dict[str, Any], td_scale: Optional[float] = None) -> Optional[float]:
    """The market's 50% line (yards, receptions) or fair P(score) (anytime TD)."""
    if market == "player_anytime_td":
        return _td_market_prob(_td_yes_prices(offers["books"]), td_scale)
    fair = _fair_over(offers["books"])
    if not fair:
        return None
    line = min(fair, key=lambda pt: abs(fair[pt] - 0.5))
    return _poisson_mean(line, fair[line]) if market in bm.POISSON_CENTER_MARKETS else line


def evaluate_player_prop(
    player: str,
    market: str,
    offers: Dict[str, Any],
    mean: float,
    seed: str,
    scale: float = 1.0,
    td_scale: Optional[float] = None,
    espn_projection: Optional[float] = None,
    espn_scale: float = 1.0,
) -> Optional[Dict[str, Any]]:
    """Best-priced side of one player prop, priced by the blended model.
    `scale` is this slate's centering factor for the market (betting_model.
    fit_projection_scale); `td_scale` is the game's TD rate scale
    (betting_model.td_rate_scale). `espn_projection` (centered by
    `espn_scale`) is the second opinion: a side ESPN doesn't also favor over
    the market gets no units. None when no book quotes a usable market."""
    books = offers["books"]
    projection, mean = mean, mean * scale
    samples = _sim(market, mean, seed, player)
    espn_samples = (_sim(market, espn_projection * espn_scale, f"{seed}|espn", player)
                    if espn_projection and espn_projection > 0 else None)

    candidates: List[Dict[str, Any]] = []
    if market == "player_anytime_td":
        yes_prices = _td_yes_prices(books)
        if not yes_prices:
            return None
        p_market = _td_market_prob(yes_prices, td_scale)
        p_model = float((samples >= 1).mean())
        for book, price in yes_prices.items():
            candidates.append(_candidate("Yes", None, book, price, p_model, p_market, 0.0))
    else:
        fair_over = _fair_over(books)
        if not fair_over:
            return None
        for book, pts in books.items():
            for point, sides in pts.items():
                if point not in fair_over:
                    continue
                p_over, p_push = bm.prob_over(samples, point)
                for side, price in sides.items():
                    if side == "Over":
                        candidates.append(_candidate(side, point, book, price, p_over, fair_over[point], p_push))
                    elif side == "Under":
                        p_under = max(0.0, 1 - p_over - p_push)
                        candidates.append(_candidate(side, point, book, price, p_under, 1 - fair_over[point], p_push))
    if not candidates:
        return None
    if espn_samples is not None:
        candidates = [_espn_check(c, espn_samples, market) for c in candidates]
    candidates = [_price_edge_check(c) for c in candidates]
    if market == "player_anytime_td":
        market_line, outlier = None, bm.projection_outlier(market, mean, market_td_prob=p_market)
    else:
        # The market's center: the quoted line whose fair P(over) is closest to 50%.
        market_line = min(fair_over, key=lambda pt: abs(fair_over[pt] - 0.5))
        outlier = bm.projection_outlier(market, mean, market_line=_outlier_center(market, offers, market_line))
    longshot = market == "player_anytime_td" and p_market < bm.TD_MIN_BOOK_PROB
    if outlier or longshot:
        candidates = [{**c, "units": 0.0, "confidence": "none", "min_price": None} for c in candidates]
    candidates = [_playable(c) for c in candidates]
    best = _best(candidates)
    # Watch: positive EV that every source agrees with but too small to size.
    best["watch"] = bool(best["units"] == 0 and best["ev"] > 0 and not outlier and not longshot and best["model_agrees"]
                         and best.get("espn_agrees") is not False)
    # Watch: the worst price at which this side would clear the bar (alerts):
    # 3% EV on our chance and a fair price on the books' (PROP_MIN_BOOK_EV).
    best["bet_at"] = (_stricter_price(bm.worst_price(best["p_win"], best["p_push"]),
                                      bm.worst_price(best["market_prob"], best["p_push"], bm.PROP_MIN_BOOK_EV))
                      if best["watch"] else None)
    pp_line = offers.get("prizepicks")
    pp_leg = (_prizepicks_leg(pp_line, samples, _pp_fair_over(offers), espn_samples, market=market, player=player)
              if pp_line is not None and market != "player_anytime_td" and not outlier else None)
    return {
        "market_line": market_line,
        # Projection far from the market -- most likely a stale projection,
        # so no units (see betting_model.projection_outlier).
        "projection_outlier": outlier,
        "longshot": longshot,  # never staked or filled (TD_MIN_BOOK_PROB)
        "type": "player_prop",
        "player": player,
        "market": market,
        "market_label": MARKET_LABELS[market],
        "projection": round(projection, 2),
        # The projection after this slate's centering -- what was simulated.
        "model_mean": round(mean, 2),
        "espn_projection": round(espn_projection, 2) if espn_projection else None,
        "prizepicks_line": pp_line,
        "prizepicks": pp_leg,
        "books_quoting": len(books),
        **best,
    }


def _side_prob(samples, side: str, line: Optional[float]) -> float:
    if side == "Yes":
        return float((samples >= 1).mean())
    over, push = bm.prob_over(samples, line)
    return over if side in ("Over", "More") else max(0.0, 1 - over - push)


# Markets where ESPN's projection is a required cross-check. Where ESPN and
# Sleeper differ by 15%+, the result lands on ESPN's side 53-60% of the time
# for rushing, receiving yards and receptions (two held-out seasons), but
# 37-45% for passing yards -- there the check only filtered noise
# (scripts/experiments/props_mean_analyze.py extras).
# Pass + rush yards (added 2026-10-15) is mostly passing yards, so it follows them.
ESPN_CHECK_EXEMPT = frozenset({"player_pass_yds", "player_pass_rush_yds"})
# An exempt bet rests on Sleeper alone, so it's capped at this many units
# when ESPN projects the other side of the line (its own P(side) < 50%).
# Week 5 2026: passing bets went 1-4 with Sleeper at 65-72% vs the books'
# 50%, e.g. Kyler Murray Under 213.5 with Sleeper 166 vs ESPN 231 (229 real).
SPLIT_PROJECTION_MAX_UNITS = 1.0


def _espn_check(c: Dict[str, Any], espn_samples, market: Optional[str] = None) -> Dict[str, Any]:
    """ESPN's probability for this side. For units, ESPN must confirm the
    edge on its own: blended with the books exactly as Sleeper is, it has to
    clear MIN_EV too, and the stake is the smaller of the two sizes. Leaning
    the same way isn't enough -- on low counts that's nearly free (2026-10-08:
    10 of week 5's 12 bets, mostly receptions Unders, had an edge from
    Sleeper alone; e.g. Brian Robinson Jr. Under 35.5 at 2.5u where ESPN had
    exactly the books' 50%). A side ESPN leans toward but doesn't confirm
    stays on the watch list (espn_confirms False). Shown but not required for
    ESPN_CHECK_EXEMPT markets, which are only capped at
    SPLIT_PROJECTION_MAX_UNITS when ESPN projects the other side."""
    p = _side_prob(espn_samples, c["side"], c["line"])
    if market in ESPN_CHECK_EXEMPT:
        c = {**c, "espn_prob": round(p, 4), "espn_agrees": None, "espn_confirms": None}
        if p < 0.5 and c["units"] > SPLIT_PROJECTION_MAX_UNITS:
            c = {**c, "units": SPLIT_PROJECTION_MAX_UNITS,
                 "confidence": bm.confidence_label(SPLIT_PROJECTION_MAX_UNITS)}
        return c
    agrees = p > c["market_prob"]
    c = {**c, "espn_prob": round(p, 4), "espn_agrees": agrees, "espn_confirms": None}
    if not agrees:
        return {**c, "units": 0.0, "confidence": "none", "espn_confirms": False}
    if c["units"] > 0:
        alt = bm.price_offer(bm.blend(p, c["market_prob"]), c["price"], c.get("p_push", 0.0))
        if alt["units"] <= 0:
            return {**c, "units": 0.0, "confidence": "none", "min_price": None, "espn_confirms": False}
        units = min(c["units"], alt["units"])
        return {**c, "units": units, "confidence": bm.confidence_label(units), "espn_confirms": True}
    return c


def _stricter_price(a: Optional[int], b: Optional[int]) -> Optional[int]:
    """Of two American price cutoffs, the one that demands the better price."""
    if a is None or b is None:
        return None
    return a if bm.american_to_decimal(a) >= bm.american_to_decimal(b) else b


def _price_edge_check(c: Dict[str, Any]) -> Dict[str, Any]:
    """A prop bet keeps its units only if the price is fair or better on the
    books' own chance (bm.PROP_MIN_BOOK_EV): the model may pick and size
    the side, but it can't override a price worse than the consensus. A bet
    that fails is flagged model_only and drops to the watch list."""
    book_ev = bm.ev(c["market_prob"], c["price"], c.get("p_push", 0.0))
    c = {**c, "book_ev": round(book_ev, 4)}
    if c["units"] > 0 and book_ev < bm.PROP_MIN_BOOK_EV:
        return {**c, "units": 0.0, "confidence": "none", "min_price": None, "model_only": True}
    if c["units"] > 0:
        c["min_price"] = _stricter_price(c.get("min_price"),
                                         bm.worst_price(c["market_prob"], c.get("p_push", 0.0), bm.PROP_MIN_BOOK_EV))
    return c


def pp_value(p_win: float, espn_p: Optional[float], market_side: float, market: Optional[str]) -> float:
    """A PrizePicks pick's chance for value math (pairs, entries): the smaller
    of our blended chance and ESPN's own blend with the books -- both sources
    must find the value, as sportsbook bets need ESPN to confirm the edge
    (2026-10-08). The blended chance alone when ESPN has no projection or the
    market is ESPN_CHECK_EXEMPT. The shown "to win" stays p_win."""
    if espn_p is None or market in ESPN_CHECK_EXEMPT:
        return p_win
    return min(p_win, bm.blend(espn_p, market_side))


def _books_chance(market: str, player: Optional[str], book_line: float, fair_at_line: float, line: float) -> float:
    """The books' fair P(over `line`) for a line far from theirs: the
    player's outcome distribution (our shape, incl. zero-game mass) with its
    mean solved so P(over book_line) equals the books' fair chance there."""
    p_zero = _p_zero(player, market) if player else None
    lo, hi = 0.2 * max(book_line, 0.5), 4.0 * max(book_line, 0.5)
    for _ in range(12):  # (hi - lo) / 4096: far finer than the books' own precision
        mid = (lo + hi) / 2
        s = bm.simulate_stat(market, mid, f"ppfar|{player}|{market}", n=4000, p_zero=p_zero)
        if bm.prob_over(s, book_line)[0] < fair_at_line:
            lo = mid
        else:
            hi = mid
    s = bm.simulate_stat(market, (lo + hi) / 2, f"ppfar|{player}|{market}", n=4000, p_zero=p_zero)
    return min(0.99, max(0.01, bm.prob_over(s, line)[0]))


def _prizepicks_leg(pp_line: float, samples, fair_over: Dict[float, float], espn_samples=None,
                    sides=frozenset({"over", "under"}), market: Optional[str] = None,
                    player: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Better side of PrizePicks' line, priced like any other offer. The
    books rarely quote PrizePicks' exact number, so the market's fair
    P(over) is taken at the nearest book line and shifted to PrizePicks'
    number along a distribution centered on the BOOKS' 50% line (2026-10-08
    fix). Shifting along our own projection's distribution was wrong for
    lines far from the books' (goblins, demons, promos) whenever the
    projection disagreed with the books: Bucky Irving More 0.5 rushing yards
    (books' line 52.5, projections 77) came out 85% where backs projected
    60+ cleared 0.5 in 498 of 498 real games."""
    nearest = min(fair_over, key=lambda pt: abs(pt - pp_line))
    model_over, push = bm.prob_over(samples, pp_line)
    if market is not None and abs(pp_line - nearest) > 0.15 * max(nearest, 1.0):
        # Far from the books' line: scale a books-shaped distribution until it
        # gives the books' fair chance at their line, then read PrizePicks' line
        # off it (an additive shift misreads zero-game mass and skew).
        market_over = _books_chance(market, player, nearest, fair_over[nearest], pp_line)
    else:
        if market is not None:
            center = min(fair_over, key=lambda pt: abs(fair_over[pt] - 0.5))
            books_sim = bm.simulate_stat(market, max(center, 0.5), f"ppmkt|{player}|{market}",
                                         p_zero=_p_zero(player, market) if player else None)
            shift = bm.prob_over(books_sim, pp_line)[0] - bm.prob_over(books_sim, nearest)[0]
        else:
            shift = model_over - bm.prob_over(samples, nearest)[0]
        market_over = min(0.99, max(0.01, fair_over[nearest] + shift))
    p_over = bm.blend(model_over, market_over)
    p_under = max(0.0, 1 - p_over - push)
    # The better side PrizePicks allows (goblins/demons are usually More only).
    if not sides & {"over", "under"}:
        return None
    over = (p_over >= p_under and "over" in sides) or "under" not in sides
    market_side = market_over if over else max(0.0, 1 - market_over - push)
    espn_p = _side_prob(espn_samples, "More" if over else "Less", pp_line) if espn_samples is not None else None
    p_win = p_over if over else p_under
    return {
        "espn_prob": round(espn_p, 4) if espn_p is not None else None,
        # What pairs and entries are priced with: the smaller of Sleeper's and
        # ESPN's blend with the books (pp_value), so a ticket needs both to
        # find the value -- the PrizePicks form of the sportsbook rule.
        "p_value": round(pp_value(p_win, espn_p, market_side, market), 4),
        # None when ESPN has no projection; pairs skip legs where it's False.
        "espn_agrees": ((espn_p > market_side) if espn_p is not None and market not in ESPN_CHECK_EXEMPT
                        else None),
        "line": pp_line,
        "side": "More" if over else "Less",
        "p_win": round(p_win, 4),
        "p_push": round(push, 4),
        "model_prob": round(model_over if over else max(0.0, 1 - model_over - push), 4),
        "market_prob": round(market_side, 4),
        "book_line": nearest,
    }


def prizepicks_pairs(props: List[Dict[str, Any]], limit: int = 25, distinct_games: bool = False) -> Dict[str, Any]:
    """Best 2-pick Power Plays (3x) from the board's PrizePicks legs.
    Same-game legs are priced with their correlation (betting_model.
    leg_correlation). PrizePicks requires players from at least two
    different teams, so same-team pairs (e.g. a QB and his receiver) and the
    same player twice are never built. Legs ESPN's projection disagrees with
    are left out, and every leg is priced at its value chance (pp_value: the
    smaller of our blend and ESPN's), so pairs and the entries built from
    these legs need both sources to find the value."""
    def value(p):
        leg = p["prizepicks"]
        return leg.get("p_value", leg["p_win"])

    legs = [p for p in props if p.get("prizepicks") and value(p) >= 0.5
            and p["prizepicks"].get("espn_agrees") is not False]
    legs.sort(key=lambda p: -value(p))

    def leg_view(p):
        # p_win here is the value chance (both sources); p_blend is our blend alone.
        return {"player": p["player"], "team": p.get("team"), "game": p.get("game"), "kickoff": p.get("kickoff"),
                "market": p["market"], "market_label": p["market_label"], "projection": p["projection"],
                "espn_projection": p.get("espn_projection"),
                **p["prizepicks"], "p_win": value(p), "p_blend": p["prizepicks"]["p_win"]}

    pairs = []
    for i, a in enumerate(legs):
        for b in legs[i + 1:]:
            if a["player"] == b["player"] or (a.get("team") and a.get("team") == b.get("team")):
                continue
            same_game = a.get("game") == b.get("game")
            if same_game and distinct_games:
                continue  # Betr cuts the multiplier on same-game picks (BETR_SAME_GAME_NOTE)
            rho = bm.leg_correlation(a["market"], b["market"], same_game, a.get("team") == b.get("team"))
            sign = (1 if a["prizepicks"]["side"] == "More" else -1) * (1 if b["prizepicks"]["side"] == "More" else -1)
            pa, pb = value(a), value(b)
            joint = bm.joint_prob(pa, pb, rho * sign)
            priced = bm.price_offer(joint, bm.POWER_PLAY_2_PRICE)
            pairs.append({"legs": [leg_view(a), leg_view(b)], "same_game": same_game,
                          "correlation": round(rho * sign, 2), "joint_prob": round(joint, 4),
                          "independent_prob": round(pa * pb, 4), **priced})
    pairs.sort(key=lambda r: -r["ev"])
    return {
        "payout": bm.POWER_PLAY_2_PRICE / 100 + 1,
        "breakeven_leg": round(bm.POWER_PLAY_2_BREAKEVEN, 4),
        "legs": [leg_view(p) for p in legs[:60]],
        "pairs": pairs[:limit],
        "positive_ev_pairs": sum(1 for r in pairs if r["ev"] > 0),
    }


def board_lines(priced: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Every priced line of an uploaded PrizePicks board (standard, goblin,
    demon), compact, for the PrizePicks tab's player search -- the ranked
    sections only carry the top lines. p_win is our blend; espn_agrees False
    flags a line ESPN's projection leans against (pairs and entries skip those)."""
    keep = ("line", "side", "p_win", "market_prob", "book_line", "espn_agrees")
    return [{"player": p["player"], "team": p.get("team"), "game": p.get("game"), "market": p["market"],
             "market_label": p["market_label"], "projection": p.get("projection"),
             "espn_projection": p.get("espn_projection"), "odds_type": p.get("odds_type", "standard"),
             **{k: p["prizepicks"].get(k) for k in keep}}
            for p in sorted(priced, key=lambda p: (p["player"], p["market"]))]


# A Betr line this far from the books' main line (share of it) is a special
# line even when its card shows one number: Josh Allen More 130.5 passing
# (books 227.5, 2026-11-09) carried the same badge as a discounted card. Its
# payout isn't in the pasted text, so it's ranked by win chance with the
# discounts instead of being paired at the standard multiplier, where a 93%
# leg would look like a large fake edge. Shakir 39.5 vs 42.5 (7%) stays standard.
BETR_OFF_MARKET_SHARE = 0.15
# Betr pays less when an entry holds two picks from one game ("edge combos";
# read off a real slip 2026-11-09): McCarthy + Daniels, both QBs in WAS @ NYG,
# 2.8x Perfect / 1.75x Flex where a cross-game 2-pick paid 3x / 2x; a 3-pick
# with one same-game pair 4x vs 6x across three games. Its reduced
# multipliers vary and aren't in the pasted text, so Betr pairs, entries and
# the safest pair use one pick per game, and correlated stacks (same-game by
# design) are off for Betr.
BETR_SAME_GAME_NOTE = "same-game picks pay less on Betr"


def _resolve_abbreviated_names(lines: List[Dict[str, Any]], matched: List[tuple]) -> List[Dict[str, Any]]:
    """Betr's "J. Jefferson" + opponent "BUF" -> the books' "Justin Jefferson":
    same market, same first initial, a full name ending in the same last name
    (suffixes dropped by normalize_name), and the player's opponent in that
    game. An ambiguous or unknown card keeps Betr's name, so it lands in
    lines_unmatched instead of being priced as the wrong player."""
    index: Dict[tuple, set] = {}
    for g, label, team, home, away, player, market, *_ in matched:
        opponent = away if team == home else home
        full = normalize_name(player)
        index.setdefault((market, opponent, full[:1]), set()).add(player)
    out = []
    for line in lines:
        name = line.get("player") or ""
        initial, _, rest = name.partition(" ")
        last = normalize_name(rest)
        candidates = [p for p in index.get((line["market"], line.get("opponent"), normalize_name(initial)[:1]), ())
                      if normalize_name(p).endswith(" " + last)] if last else []
        out.append({**line, "player": candidates[0]} if len(candidates) == 1 else line)
    return out


def price_uploaded_board(uploaded: Dict[str, Any], matched: List[tuple], week: int, scales: Dict[str, float],
                         td_scales: Dict[str, Optional[float]], espn_means: Dict[Tuple[str, str], Optional[float]],
                         espn_scales: Dict[str, float]) -> Dict[str, Any]:
    """The prizepicks section from the user's uploaded board (prizepicks_board):
    every line whose player and stat the books also price, standard lines
    paired into 2-picks, goblins/demons ranked by hit chance (their payouts
    aren't in the file, so no EV). Lines without a book market are skipped."""
    by_key = {(normalize_name(m[5]), m[6]): m for m in matched}
    priced: List[Dict[str, Any]] = []
    unmatched = 0
    platform = uploaded.get("platform") or "prizepicks"
    if platform == "betr":
        uploaded = {**uploaded, "lines": _resolve_abbreviated_names(uploaded.get("lines") or [], matched)}
    # A player can have a dozen lines in one stat (standard, goblins, demons);
    # the simulation is the same for all of them (same seed), so lines are
    # walked grouped by (player, stat) and simulated once per group. Only the
    # current group's samples are kept, so memory stays flat.
    lines = sorted(uploaded.get("lines") or [], key=lambda l: (normalize_name(l["player"]), l["market"]))
    sim_key, samples, esamp = None, None, None
    for line in lines:
        m = by_key.get((normalize_name(line["player"]), line["market"]))
        if not m:
            unmatched += 1
            continue
        g, label, team, home, away, player, market, offers, mean = m
        seed = f"{week}|{player}|{market}"
        model_mean = mean * scales.get(market, 1.0)
        espn_mean = espn_means.get((player, market))
        if sim_key != (player, market):
            sim_key = (player, market)
            samples = _sim(market, model_mean, seed, player)
            esamp = (_sim(market, espn_mean * espn_scales.get(market, 1.0), f"{seed}|espn", player)
                     if espn_mean and espn_mean > 0 else None)
        allowed = set(line.get("allowed") or ["over", "under"])
        odds_type = line.get("odds_type", "standard")
        if market == "player_anytime_td":
            if line["line"] != 0.5 or "over" not in allowed:
                continue
            p_mkt = _td_market_prob(_td_yes_prices(offers["books"]), td_scales.get(g["id"]))
            if p_mkt is None:
                continue
            p_mod = float((samples >= 1).mean())
            ep = float((esamp >= 1).mean()) if esamp is not None else None
            p_td = bm.blend(p_mod, p_mkt)
            leg = {"line": 0.5, "side": "More", "p_win": round(p_td, 4), "p_push": 0.0,
                   "p_value": round(pp_value(p_td, ep, p_mkt, market), 4),
                   "model_prob": round(p_mod, 4), "market_prob": round(p_mkt, 4), "book_line": None,
                   "espn_prob": round(ep, 4) if ep is not None else None,
                   "espn_agrees": (ep > p_mkt) if ep is not None else None}
            outlier = bm.projection_outlier(market, model_mean, market_td_prob=p_mkt)
        else:
            fair = _fair_over(offers["books"])
            if not fair:
                continue
            leg = _prizepicks_leg(line["line"], samples, _pp_fair_over(offers), esamp, sides=allowed, market=market,
                                  player=player)
            if leg is None:
                continue
            main_line = min(fair, key=lambda pt: abs(fair[pt] - 0.5))
            outlier = bm.projection_outlier(market, model_mean, market_line=_outlier_center(market, offers, main_line))
            if (platform == "betr" and odds_type == "standard"
                    and abs(line["line"] - main_line) > BETR_OFF_MARKET_SHARE * max(main_line, 1.0)):
                odds_type = "discount"
        if outlier:
            continue  # stale projection: don't rank it
        priced.append({"player": player, "team": team, "game": label, "kickoff": g.get("commence_time"),
                       "home": home, "away": away, "allowed": sorted(allowed),
                       "market": market, "market_label": MARKET_LABELS[market], "projection": round(mean, 2),
                       "espn_projection": round(espn_mean, 2) if espn_mean else None,
                       "odds_type": odds_type, "prizepicks": leg})

    betr = platform == "betr"
    section = prizepicks_pairs([p for p in priced if p["odds_type"] == "standard"], distinct_games=betr)

    def ranked(kind):
        rows = [p for p in priced if p["odds_type"] == kind and p["prizepicks"].get("espn_agrees") is not False]
        rows.sort(key=lambda p: -p["prizepicks"]["p_win"])
        return [{k: v for k, v in p.items() if k != "prizepicks"} | p["prizepicks"] for p in rows[:25]]

    return {**section, "source": "upload", "platform": platform, "uploaded_at": uploaded.get("uploaded_at"),
            "lines_priced": len(priced), "lines_unmatched": unmatched,
            "goblins": ranked("goblin"), "demons": ranked("demon"), "discounts": ranked("discount"),
            "board_lines": board_lines(priced),
            # Stacks are same-game by design, and Betr cuts the payout on those.
            "stacks": [] if betr else correlated_stacks([p for p in priced if p["odds_type"] == "standard"]),
            "most_likely": most_likely([p for p in priced if p["odds_type"] != "demon"], distinct_games=betr)}


# Correlated stacks (2026-10-08): PrizePicks pays fixed multipliers that
# assume independent picks, but some picks in one game move together -- a QB
# and his own receiver (+0.38 passing yds vs receiving yds, n=4,508), and
# opposing backs apart (-0.19). A same-game pair whose chosen sides correlate
# positively hits together more often than the payout assumes. Stacks are
# priced from the BOOKS' chances only (no projections) plus the measured
# correlations (betting_model.LEG_CORRELATION), with a third pick from
# another game. Founder confirmed (2026-10-08) PrizePicks only requires two
# teams per entry -- 5 from one team and 1 from another is fine -- so stacks
# can be 3 picks (a correlated pair + 1) or 4 (a QB, two of his receivers in
# the same direction, + 1 from another game).
STACK_MIN_RHO = 0.15
STACK_SIZE = 3
_RECEIVING = ("player_reception_yds", "player_receptions")


def _p_all(legs: List[Dict[str, Any]]) -> float:
    """P(every pick hits) with same-game legs correlated (teammates and
    opponents, LEG_CORRELATION, More/Less signs applied)."""
    return float(_hit_distribution(legs)[len(legs)])


class TicketError(ValueError):
    pass


def price_ticket(legs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """A user-built PrizePicks ticket (the entry-builder tray): PrizePicks'
    rules checked (2-6 picks, one per player and stat, 2+ teams), then the
    hit-count distribution with same-game correlation (two stats of one
    player use the measured same-player value). legs: {player, team, game,
    market, side: More|Less, line, p_win}."""
    if not 2 <= len(legs) <= 6:
        raise TicketError("An entry has 2 to 6 picks.")
    if len({(normalize_name(l["player"]), l["market"]) for l in legs}) < len(legs):
        raise TicketError("PrizePicks allows one pick per player and stat.")
    for i, a in enumerate(legs):
        for b in legs[i + 1:]:
            if normalize_name(a["player"]) == normalize_name(b["player"]) and bm.same_player_correlation(
                    a["market"], b["market"], _positions.get(normalize_name(a["player"]))) is None:
                raise TicketError(f"Two {a['player']} picks: we haven't measured how {a['market'].removeprefix('player_')} "
                                  f"and {b['market'].removeprefix('player_')} move together, so this can't be priced.")
    if len({l.get("team") for l in legs if l.get("team")}) < 2:
        raise TicketError("PrizePicks needs players from at least two teams.")
    clean = [{**l, "p_win": min(0.99, max(0.01, float(l["p_win"])))} for l in legs]
    dist = _hit_distribution(clean)
    n = len(clean)
    independent = float(np.prod([l["p_win"] for l in clean]))
    return {"size": n, "p_all": round(float(dist[n]), 4), "p_independent": round(independent, 4),
            "hits": [round(float(x), 4) for x in dist],
            "breakeven_power": round(1 / float(dist[n]), 2) if dist[n] > 0 else None}


def _hit_distribution(legs: List[Dict[str, Any]]) -> np.ndarray:
    """P(k picks hit), k = 0..n, with same-game legs correlated (two stats
    of one player at the measured same-player value)."""
    n = len(legs)
    corr = np.eye(n)
    for i in range(n):
        for j in range(i + 1, n):
            a, b = legs[i], legs[j]
            sign = (1 if a["side"] == "More" else -1) * (1 if b["side"] == "More" else -1)
            name = normalize_name(a["player"])
            if name == normalize_name(b["player"]):
                rho = bm.same_player_correlation(a["market"], b["market"], _positions.get(name)) or 0.0
                corr[i, j] = corr[j, i] = sign * rho
            elif a["game"] == b["game"]:
                same_team = bool(a.get("team")) and a.get("team") == b.get("team")
                corr[i, j] = corr[j, i] = sign * bm.leg_correlation(a["market"], b["market"], True, same_team)
    return bm.hit_count_distribution([l["p_win"] for l in legs], corr, "stack|" + "|".join(l["player"] for l in legs))


def correlated_stacks(rows: List[Dict[str, Any]], payout: float = bm.POWER_PAYOUTS[STACK_SIZE],
                      top: int = 8, payout_4: float = bm.POWER_PAYOUTS[4]) -> List[Dict[str, Any]]:
    """Best Power stacks: 3-pick (a positively correlated same-game pair plus
    the likeliest pick from another game) and 4-pick (a QB and two of his
    receivers in the same direction, plus one from another game), all at the
    books' fair chance at PrizePicks' line. rows: {player, team, game,
    kickoff, market, market_label, odds_type, prizepicks: leg}; standard
    lines only."""
    legs = []
    for r in rows:
        leg = r.get("prizepicks") or {}
        if ((r.get("odds_type") or "standard") != "standard" or leg.get("market_prob") is None or not r.get("game")
                or r["market"] == "player_anytime_td"):
            continue  # TDs: books quote Yes only, so a "No" chance would lean on our de-vig, not the books
        q, push = float(leg["market_prob"]), float(leg.get("p_push") or 0.0)
        other = "Less" if leg["side"] == "More" else "More"
        allowed = {a.lower() for a in (r.get("allowed") or ["over", "under"])}
        for side, p in ((leg["side"], q), (other, max(0.0, 1 - q - push))):
            if ("over" if side == "More" else "under") not in allowed:
                continue  # PrizePicks doesn't offer this side on this line
            legs.append({"player": r["player"], "team": r.get("team"), "game": r["game"], "kickoff": r.get("kickoff"),
                         "market": r["market"], "market_label": r.get("market_label") or MARKET_LABELS.get(r["market"]),
                         "side": side, "line": leg["line"], "p_win": round(p, 4), "odds_type": "standard"})
    by_game: Dict[str, List[Dict[str, Any]]] = {}
    for l in legs:
        by_game.setdefault(l["game"], []).append(l)
    anchors = []
    for game, gl in by_game.items():
        for i, a in enumerate(gl):
            for b in gl[i + 1:]:
                if a["player"] == b["player"]:
                    continue
                sign = (1 if a["side"] == "More" else -1) * (1 if b["side"] == "More" else -1)
                rho = sign * bm.leg_correlation(a["market"], b["market"], True, bool(a["team"]) and a["team"] == b["team"])
                if rho >= STACK_MIN_RHO:
                    anchors.append((bm.joint_prob(a["p_win"], b["p_win"], rho), rho, a, b))
    anchors.sort(key=lambda x: -x[0])
    out, used = [], set()
    for joint, rho, a, b in anchors:
        if a["player"] in used or b["player"] in used:
            continue
        thirds = [l for l in legs if l["game"] != a["game"] and l["player"] not in used]
        if not thirds:
            break
        c = max(thirds, key=lambda l: l["p_win"])
        p_all = joint * c["p_win"]
        independent = a["p_win"] * b["p_win"] * c["p_win"]
        out.append({"size": STACK_SIZE, "type": "power", "legs": [a, b, c], "p_all": round(p_all, 4),
                    "p_independent": round(independent, 4), "lift": round(p_all / independent, 3) if independent else None,
                    "correlation": round(rho, 2), "payout": payout, "ev": round(p_all * payout - 1, 4)})
        used.update({a["player"], b["player"], c["player"]})
        if len(out) >= top:
            break

    # 4-pick: QB + his two likeliest receivers on the same side + one from another game.
    four, used4 = [], set()
    qbs = sorted((l for l in legs if l["market"] == "player_pass_yds"), key=lambda l: -l["p_win"])
    for qb in qbs:
        if qb["player"] in used4:
            continue
        mates = sorted((l for l in legs if l["team"] == qb["team"] and l["side"] == qb["side"] and l["market"] in _RECEIVING
                        and l["player"] not in used4 and l["player"] != qb["player"]), key=lambda l: -l["p_win"])
        pair, names = [], set()
        for m in mates:
            if m["player"] not in names:
                pair.append(m)
                names.add(m["player"])
            if len(pair) == 2:
                break
        thirds = [l for l in legs if l["game"] != qb["game"] and l["player"] not in used4]
        if len(pair) < 2 or not thirds:
            continue
        c = max(thirds, key=lambda l: l["p_win"])
        stack = [qb, *pair, c]
        p_all = _p_all(stack)
        independent = float(np.prod([l["p_win"] for l in stack]))
        four.append({"size": 4, "type": "power", "legs": stack, "p_all": round(p_all, 4),
                     "p_independent": round(independent, 4), "lift": round(p_all / independent, 3) if independent else None,
                     "correlation": None, "payout": payout_4, "ev": round(p_all * payout_4 - 1, 4)})
        used4.update(l["player"] for l in stack)
        if len(four) >= top // 2:
            break
    return sorted(out + four, key=lambda s: -s["ev"])


def most_likely(rows: List[Dict[str, Any]], distinct_games: bool = False) -> Dict[str, Any]:
    """The PrizePicks picks most likely to win: calibrated win chance >=
    MOST_LIKELY_MIN, backed by our engine (its chance >= the books'), not
    contradicted by ESPN and not a part-time player (lagged snap share under
    MOST_LIKELY_MIN_SNAP; unknown shares pass), one pick per player (its likeliest line), best
    first. `engine_edge` is how far the blended chance sits above the books'. Plus the safest 2-pick from two teams (P(both),
    same-game correlation included). rows: {player, team, game, kickoff,
    home, away, market, market_label, odds_type, prizepicks: leg}. Stale
    projections are already left out by the callers."""
    best: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        leg = r.get("prizepicks") or {}
        if leg.get("p_win", 0) < bm.MOST_LIKELY_MIN or leg.get("espn_agrees") is False:
            continue
        if _snap_share.get(normalize_name(r["player"]), 1.0) < bm.MOST_LIKELY_MIN_SNAP:
            continue  # part-time: its low tail is fatter than modeled
        model, books = leg.get("model_prob"), leg.get("market_prob")
        if model is not None and books is not None and model < books:
            continue  # the engine doesn't back it: the books alone aren't an edge
        pick = {"player": r["player"], "team": r.get("team"), "game": r.get("game"), "kickoff": r.get("kickoff"),
                "home": r.get("home"), "away": r.get("away"), "market": r["market"],
                "market_label": r.get("market_label"), "odds_type": r.get("odds_type", "standard"),
                "side": leg["side"], "line": leg["line"], "p_win": leg["p_win"],
                "market_prob": books, "model_prob": model, "espn_agrees": leg.get("espn_agrees"),
                "engine_edge": round(leg["p_win"] - books, 4) if books is not None else None}
        if r["player"] not in best or pick["p_win"] > best[r["player"]]["p_win"]:
            best[r["player"]] = pick
    picks = sorted(best.values(), key=lambda p: -p["p_win"])[:bm.MOST_LIKELY_COUNT]
    pair = None
    for i, a in enumerate(picks):
        for b in picks[i + 1:]:
            if not a.get("team") or a.get("team") == b.get("team"):
                continue  # PrizePicks needs two teams
            if distinct_games and a.get("game") == b.get("game"):
                continue  # Betr pays less on same-game picks
            sign = (1 if a["side"] == "More" else -1) * (1 if b["side"] == "More" else -1)
            rho = sign * bm.leg_correlation(a["market"], b["market"], a.get("game") == b.get("game"), False)
            joint = bm.joint_prob(a["p_win"], b["p_win"], rho)
            if pair is None or joint > pair["p_both"]:
                pair = {"legs": [a["player"], b["player"]], "p_both": round(joint, 4)}
    return {"min_p_win": bm.MOST_LIKELY_MIN, "picks": picks, "safest_pair": pair}


def prizepicks_entries(legs: List[Dict[str, Any]], power: Optional[Dict[int, float]] = None,
                       flex: Optional[Dict[int, Dict[int, float]]] = None, pool: int = 12,
                       per_size: int = 3, distinct_games: bool = False) -> List[Dict[str, Any]]:
    """Best PrizePicks entries -- 3-6 pick Power (2-pick Power is the pairs
    list) and 2-6 pick Flex -- from the most likely
    legs. Rules: one pick per player and players from at least two teams.
    Players in the same game -- opponents and teammates alike (a 3+ pick
    entry can hold a QB and his own receiver) -- are simulated together
    (leg correlation); different games are independent."""
    from itertools import combinations
    power = bm.POWER_PAYOUTS if power is None else power
    flex = bm.FLEX_PAYOUTS if flex is None else flex
    top = sorted(legs, key=lambda l: -l["p_win"])[:pool]
    out: List[Dict[str, Any]] = []
    for size in range(2, 7):
        if size not in power and size not in flex:
            continue
        found: Dict[str, List[Dict[str, Any]]] = {"power": [], "flex": []}
        for combo in combinations(top, size):
            if len({l["player"] for l in combo}) < size or len({l.get("team") for l in combo}) < 2:
                continue
            if distinct_games and len({l.get("game") for l in combo}) < size:
                continue  # Betr pays less on same-game picks (BETR_SAME_GAME_NOTE)
            corr = np.eye(size)
            for i, a in enumerate(combo):
                for j in range(i + 1, size):
                    b = combo[j]
                    if a.get("game") and a.get("game") == b.get("game"):
                        sign = (1 if a["side"] == "More" else -1) * (1 if b["side"] == "More" else -1)
                        same_team = bool(a.get("team")) and a.get("team") == b.get("team")
                        corr[i, j] = corr[j, i] = sign * bm.leg_correlation(a["market"], b["market"], True, same_team)
            dist = bm.hit_count_distribution([l["p_win"] for l in combo], corr, "|".join(l["player"] for l in combo))
            power_table = {size: power[size]} if size >= 3 and power.get(size) else None
            for kind, table in (("power", power_table), ("flex", flex.get(size))):
                if not table:
                    continue
                found[kind].append({"size": size, "type": kind, "ev": round(bm.entry_ev(dist, table), 4),
                                    "p_all": round(float(dist[size]), 4), "payouts": table,
                                    "p_paid": round(float(sum(dist[k] for k in table)), 4),
                                    "legs": list(combo)})
        for kind in ("power", "flex"):
            out.extend(sorted(found[kind], key=lambda e: -e["ev"])[:per_size])
    return out


def fill_card(recs: List[Dict[str, Any]], existing: frozenset = frozenset(), kind: Optional[str] = None) -> int:
    """Top the week's card up to MIN_CARD_PICKS: when fewer lines are bets,
    the best remaining ones (lines already staked this week first, then the
    watch list, then highest EV; never a stale-projection outlier or TD
    longshot) become "Best available" picks at FILL_UNITS. `existing` is the
    week's staked lines on record: one that has since kicked off (or left the
    pool) still counts, so the card isn't refilled with leftovers as games
    start. Mutates recs; returns how many were filled. `kind` overrides the
    tracked kind (college rows are tracked as cfb_game)."""

    def key(r):
        return (kind or r["type"], r["player"] if r["type"] == "player_prop" else r["game"], r["market"])

    pool = [r for r in recs if r["units"] == 0 and not r.get("projection_outlier") and not r.get("longshot")]
    bets = {key(r) for r in recs if r["units"] > 0}
    kinds = {kind} if kind else {"player_prop", "game"}
    gone = {k for k in existing if k[0] in kinds} - bets - {key(r) for r in pool}
    need = bm.MIN_CARD_PICKS - sum(1 for r in recs if r["units"] > 0) - len(gone)
    if need <= 0:
        return 0
    pool.sort(key=lambda r: (key(r) not in existing, not r.get("watch"), -r["ev"]))
    for r in pool[:need]:
        r.update(units=bm.FILL_UNITS, confidence="fill", card_fill=True)
    return min(need, len(pool))


async def _staked_keys(season: int, week: int) -> frozenset:
    try:
        return frozenset(await asyncio.to_thread(staked_keys, season, week))
    except Exception as e:  # noqa: BLE001 - tracking must never break the board
        logger.warning("Reading card fills failed: %s", e)
        return frozenset()


def _candidate(side, point, book, price, p_model, p_market, p_push) -> Dict[str, Any]:
    p = bm.blend(p_model, p_market)
    priced = bm.price_offer(p, price, p_push)
    # The model must agree with the side; a market-only "edge" is just vig noise.
    if p_model <= p_market:
        priced = {**priced, "units": 0.0, "confidence": "none"}
    return {
        "model_agrees": p_model > p_market,
        "side": side,
        "line": point,
        "book": BOOK_LABELS.get(book, book),
        "playable": _is_mine(book),
        "price": int(price),
        "model_prob": round(p_model, 4),
        "market_prob": round(p_market, 4),
        **priced,
    }


def _is_mine(book: str) -> bool:
    mine = my_books()
    return mine is None or book in mine


# ---------------------------------------------------------------------------
# Game lines
# ---------------------------------------------------------------------------

def evaluate_game(game: Dict[str, Any], model: Optional[Dict[str, Any]] = None,
                  sds: Tuple[float, float] = (bm.SPREAD_SD, bm.TOTAL_SD), model_weight: float = bm.GAME_MODEL_WEIGHT,
                  max_units: float = bm.MAX_UNITS, key_numbers: Optional[bool] = None) -> List[Dict[str, Any]]:
    """Best-priced side of the spread and the total for one game.

    `model` (optional): {"margin", "total"} -- the projected home margin and
    total (NFL: Sleeper team points; college: ESPN's predictor margin, no
    total) -- plus "check_margin" / "check_total" cross-checks. Where the
    model has a value the win probability is blended 30/70 with the
    consensus and a side needs the model (and check) to favor it; where it
    doesn't, sims center on consensus and only an off-market book's price
    can show an edge. `sds`: (margin, total) error SDs for the sport;
    `model_weight` / `max_units` let a less-proven model count for less. NFL
    model_weight is 0 (bm.GAME_MODEL_WEIGHT): the model is shown for
    reference but neither moves the price nor gates a side, so an edge is a
    book off the market. key_numbers (default: on for the NFL SDs) prices
    spreads with the key-number margin distribution."""
    home, away = game.get("home_team"), game.get("away_team")
    spreads: List[Tuple[str, str, float, float]] = []   # (book, team, point, price)
    totals: List[Tuple[str, str, float, float]] = []    # (book, Over/Under, point, price)
    for book in game.get("bookmakers") or []:
        for m in book.get("markets") or []:
            for o in m.get("outcomes") or []:
                if o.get("point") is None or o.get("price") is None:
                    continue
                row = (book["key"], o["name"], float(o["point"]), float(o["price"]))
                (spreads if m.get("key") == "spreads" else totals if m.get("key") == "totals" else []).append(row)
    home_spread = bm.median(pt for _, team, pt, _ in spreads if team == home)
    total_line = bm.median(pt for _, side, pt, _ in totals if side == "Over")
    if home_spread is None or total_line is None:
        return []
    seed = f"{game.get('id')}|game"
    margin_sd, total_sd = sds
    if key_numbers is None:
        key_numbers = sds == (bm.SPREAD_SD, bm.TOTAL_SD)
    market = bm.simulate_game(home_spread, total_line, seed, margin_sd=margin_sd, total_sd=total_sd,
                              key_numbers=key_numbers)
    model = model or {}
    # Which kinds the model (and its check) actually covers.
    has_model = {"spread": model.get("margin") is not None, "total": model.get("total") is not None}
    has_check = {"spread": model.get("check_margin") is not None, "total": model.get("check_total") is not None}
    sims = {"model": None, "check": None}
    if any(has_model.values()):
        sims["model"] = bm.simulate_game(-model["margin"] if has_model["spread"] else home_spread,
                                         model["total"] if has_model["total"] else total_line,
                                         seed + "|model", margin_sd=margin_sd, total_sd=total_sd)
    if any(has_check.values()):
        sims["check"] = bm.simulate_game(-model["check_margin"] if has_check["spread"] else home_spread,
                                         model["check_total"] if has_check["total"] else total_line,
                                         seed + "|check", margin_sd=margin_sd, total_sd=total_sd)
    label = f"{_team(away) or away} @ {_team(home) or home}"
    out = []

    def side_probs(sim, kind, name, point):
        margin, total = sim
        if kind == "spread":
            diff = (margin if name == home else -margin) + point
        else:
            diff = (total - point) if name == "Over" else (point - total)
        return float((diff > 0).mean()), float((diff == 0).mean())

    def best_of(rows, kind):
        cands = []
        for book, name, point, price in rows:
            p_mkt, p_push = side_probs(market, kind, name, point)
            p_mod = side_probs(sims["model"], kind, name, point)[0] if has_model[kind] else None
            p_check = side_probs(sims["check"], kind, name, point)[0] if has_check[kind] else None
            priced = bm.price_offer(bm.blend(p_mod, p_mkt, model_weight), price, p_push)
            if priced["units"] > max_units:
                priced = {**priced, "units": max_units, "confidence": bm.confidence_label(max_units)}
            # With no model weight the model and its check are information
            # only; with weight they must favor the side.
            gated = model_weight > 0
            agrees = p_mod is None or not gated or p_mod > p_mkt
            check_ok = None if p_check is None or not gated else p_check > p_mkt
            if not agrees or check_ok is False:
                priced = {**priced, "units": 0.0, "confidence": "none"}
            side = (_team(name) or name) if kind == "spread" else name
            if not _is_mine(book):
                priced = {**priced, "units": 0.0, "confidence": "none", "min_price": None}
            cands.append({"side": side, "line": point, "book": BOOK_LABELS.get(book, book), "price": int(price),
                          "playable": _is_mine(book),
                          "model_prob": round(p_mod, 4) if p_mod is not None else None,
                          "market_prob": round(p_mkt, 4), "check_prob": round(p_check, 4) if p_check is not None else None,
                          "watch": bool((p_mod is not None or not gated) and agrees and check_ok is not False
                                        and priced["ev"] > 0 and priced["units"] == 0),
                          **priced})
            if cands[-1]["watch"]:
                cands[-1]["bet_at"] = bm.worst_price(priced["p_win"], priced["p_push"])
        return _best(cands) if cands else None

    for kind, rows, consensus in (("spread", spreads, home_spread), ("total", totals, total_line)):
        best = best_of(rows, kind)
        if best:
            out.append({
                "type": "game",
                "game": label,
                "kickoff": game.get("commence_time"),
                "market": kind,
                "market_label": "Spread" if kind == "spread" else "Total",
                "consensus_line": consensus,
                # Model projections in the market's terms: home spread (negative =
                # home favored) or total points.
                "model_line": ((round(-model["margin"], 1) if kind == "spread" else round(model["total"], 1))
                               if has_model[kind] else None),
                "check_line": ((round(-model["check_margin"], 1) if kind == "spread" else round(model["check_total"], 1))
                               if has_check[kind] else None),
                "books_quoting": len({r[0] for r in rows}),
                **best,
            })
    return out


def game_combos(game: Dict[str, Any], model: Optional[Dict[str, Any]] = None,
                sds: Tuple[float, float] = (bm.SPREAD_SD, bm.TOTAL_SD),
                model_weight: float = bm.GAME_MODEL_WEIGHT) -> Optional[Dict[str, Any]]:
    """Cover + over/under same-game parlays at the consensus spread and
    total: the chance each combo hits and its fair (no-vig) odds. The Odds
    API has no same-game-parlay prices, so these are for comparing with the
    sportsbook's own SGP price -- value is a book paying more than fair."""
    home, away = game.get("home_team"), game.get("away_team")
    rows = [(m.get("key"), o) for b in game.get("bookmakers") or [] for m in b.get("markets") or []
            for o in m.get("outcomes") or [] if o.get("point") is not None]
    home_spread = bm.median(o["point"] for k, o in rows if k == "spreads" and o["name"] == home)
    total_line = bm.median(o["point"] for k, o in rows if k == "totals" and o["name"] == "Over")
    if home_spread is None or total_line is None:
        return None
    margin_mean, total_mean = -home_spread, total_line
    if model and model.get("margin") is not None:
        margin_mean = bm.blend(model["margin"], -home_spread, model_weight)
    if model and model.get("total") is not None:
        total_mean = bm.blend(model["total"], total_line, model_weight)
    home_favored = home_spread < 0
    rho = bm.COVER_TOTAL_RHO * (1 if home_favored else -1)
    margin, total = bm.simulate_game_joint(margin_mean, total_mean, rho, f"{game.get('id')}|combo",
                                           margin_sd=sds[0], total_sd=sds[1],
                                           key_numbers=sds == (bm.SPREAD_SD, bm.TOTAL_SD))
    h, a = _team(home) or home, _team(away) or away
    combos = []
    for team, cover in ((h, margin + home_spread > 0), (a, -margin - home_spread > 0)):
        team_line = home_spread if team == h else -home_spread
        for side, hit in (("Over", total > total_line), ("Under", total < total_line)):
            p = float((cover & hit).mean())
            combos.append({"label": f"{team} {'+' if team_line > 0 else ''}{team_line:g} & {side} {total_line:g}",
                           "team": team, "spread": team_line, "total_side": side, "total": total_line,
                           "prob": round(p, 4), "fair_odds": bm.fair_american(p)})
    combos.sort(key=lambda c: -c["prob"])
    return {"game": f"{a} @ {h}", "kickoff": game.get("commence_time"), "favorite": h if home_favored else a,
            "modeled": bool(model), "combos": combos}


def _team_points(sleeper_rows: List[Dict[str, Any]], espn: Dict[str, Dict[str, Any]]) -> Tuple[Dict[str, float], Dict[str, float]]:
    """Projected points per team: 6 x rushing/receiving TDs + kicker points.
    Returns (Sleeper, ESPN) -- ESPN's projections here have no kickers, so
    its version reuses Sleeper's kicker points."""
    sleeper: Dict[str, float] = {}
    kicker: Dict[str, float] = {}
    for r in sleeper_rows:
        st = r.get("stats") or {}
        p = r.get("player") or {}
        team = odds_service.normalize_team(r.get("team") or p.get("team"))
        if not team:
            continue
        if p.get("position") in ("QB", "RB", "WR", "TE"):
            sleeper[team] = sleeper.get(team, 0.0) + 6 * (float(st.get("rush_td") or 0) + float(st.get("rec_td") or 0))
        elif p.get("position") == "K":
            k = 3 * float(st.get("fgm") or 0) + float(st.get("xpm") or 0)
            kicker[team] = kicker.get(team, 0.0) + k
    espn_pts: Dict[str, float] = {}
    for row in espn.values():
        team = odds_service.normalize_team(row.get("team"))
        if team:
            espn_pts[team] = espn_pts.get(team, 0.0) + 6 * (float(row.get("rush_td") or 0) + float(row.get("rec_td") or 0))
    for team, k in kicker.items():
        sleeper[team] = sleeper.get(team, 0.0) + k
        if team in espn_pts:
            espn_pts[team] += k
    return sleeper, espn_pts


def game_models(games: List[Dict[str, Any]], sleeper_pts: Dict[str, float], espn_pts: Dict[str, float],
                win_probs: Dict[str, float]) -> Dict[str, Dict[str, Any]]:
    """Per game id: projected home margin / total (Sleeper), and the ESPN
    checks. Totals are centered so the slate's median model total matches
    the market's (same idea as betting_model.fit_projection_scale)."""
    def consensus_total(g):
        return _consensus_total(g)

    raw = {}
    for g in games:
        h, a = _team(g.get("home_team")), _team(g.get("away_team"))
        if h in sleeper_pts and a in sleeper_pts:
            raw[g["id"]] = (g, h, a)
    ratios = [(sleeper_pts[h] + sleeper_pts[a]) / consensus_total(g)
              for g, h, a in raw.values() if consensus_total(g)]
    espn_ratios = [(espn_pts[h] + espn_pts[a]) / consensus_total(g)
                   for g, h, a in raw.values() if consensus_total(g) and h in espn_pts and a in espn_pts]
    scale = 1 / bm.median(ratios) if len(ratios) >= bm.CENTERING_MIN_PROPS else 1.0
    espn_scale = 1 / bm.median(espn_ratios) if len(espn_ratios) >= bm.CENTERING_MIN_PROPS else 1.0
    out = {}
    for gid, (g, h, a) in raw.items():
        out[gid] = {
            "margin": (sleeper_pts[h] - sleeper_pts[a]) * scale,
            "total": (sleeper_pts[h] + sleeper_pts[a]) * scale,
            "check_margin": bm.margin_from_win_prob(win_probs[h]) if h in win_probs else None,
            "check_total": (espn_pts[h] + espn_pts[a]) * espn_scale if h in espn_pts and a in espn_pts else None,
        }
    return out


# ---------------------------------------------------------------------------
# Board
# ---------------------------------------------------------------------------

def _consensus_total(game: Dict[str, Any]) -> Optional[float]:
    return bm.median(o["point"] for b in game.get("bookmakers") or [] for m in b.get("markets") or []
                     if m.get("key") == "totals" for o in m.get("outcomes") or []
                     if o.get("name") == "Over" and o.get("point") is not None)


async def build_board(force: bool = False) -> Dict[str, Any]:
    """This week's NFL board, from the 15-minute memory cache or built now.
    Concurrent callers share one build (the page asks for the board and the
    PrizePicks entries at once; on a cold start both used to build it)."""
    cached = _board_cache.get("board")
    if cached and not force and time.monotonic() - cached[0] < _BOARD_TTL_SECONDS:
        return cached[1]
    async with _build_lock("board"):
        cached = _board_cache.get("board")
        if cached and time.monotonic() - cached[0] < (5 if force else _BOARD_TTL_SECONDS):
            return cached[1]  # finished while we waited
        board = await _build_board_now()
    await _store_board("nfl", board)
    return board


async def _build_board_now() -> Dict[str, Any]:

    from app.core.config import settings
    if not settings.ODDS_API_KEY:
        return {"available": False, "detail": "Betting odds aren't configured (ODDS_API_KEY is not set).",
                "disclaimer": DISCLAIMER}

    now = datetime.now(timezone.utc)
    # Only games that haven't kicked off: in-game odds aren't what we'd
    # recommend, and they'd pollute the tracked record. Once this week's are
    # all under way (Monday night), next week's games (odds_service.upcoming_games).
    games, _ = odds_service.upcoming_games(await odds_service.get_game_lines(), now)
    state = await sleeper_service.get_nfl_state()
    week = state.get("week") if isinstance(state, dict) else None
    season = int(state.get("season") or now.year) if isinstance(state, dict) else now.year
    # The games' own dates decide the week: Sleeper's flips mid-week, and
    # adding 1 to it after Monday night counted the flip twice.
    week = _board_week(games, season) or week
    try:  # the card's picks for games under way stay visible until they end
        from app.services.betting_tracking import live_picks
        live = await asyncio.to_thread(live_picks, now)
        for r in live:
            r["market_label"] = MARKET_LABELS.get(r["market"], r["market"].capitalize())
    except Exception as e:  # noqa: BLE001 - the board never depends on it
        logger.warning("Live picks unavailable: %s", type(e).__name__)
        live = []
    if not games or not week:
        return {"available": False, "detail": "No NFL lines available right now.", "disclaimer": DISCLAIMER,
                "live": live}

    rows, espn, win_probs = await asyncio.gather(fetch_weekly_projections(season, int(week)),
                                                 fetch_espn_weekly_projections(season, int(week)),
                                                 fetch_home_win_probs(season, int(week)))
    projections = _projection_index(rows)
    try:
        snaps = await _lagged_snap_shares(season, int(week))
    except Exception as e:  # noqa: BLE001 - without it most_likely just isn't snap-filtered
        logger.warning("Snap shares unavailable: %s", e)
        snaps = {}
    _snap_share.clear()
    _snap_share.update(snaps)

    sem = asyncio.Semaphore(_PROP_CONCURRENCY)

    async def props_for(g):
        async with sem:
            return g, await odds_service.get_event_props(g["id"], g.get("commence_time"))

    fetched = await asyncio.gather(*(props_for(g) for g in games))

    games_without_props: List[str] = []
    unmatched = 0
    matched = []  # (game, label, team, home, away, player, market, offers, mean)
    _zero_catch.clear()
    _zero_rush.clear()
    for g, event in fetched:
        home, away = _team(g.get("home_team")), _team(g.get("away_team"))
        teams = (home, away)
        label = f"{away} @ {home}"
        if not event:
            games_without_props.append(label)
            continue
        for (player, market), offers in _group_offers(event).items():
            team = next((t for t in teams if projections.get((normalize_name(player), t)) is not None), None)
            stats = projections.get((normalize_name(player), team)) if team else None
            mean = _projected_mean(stats, market) if stats else None
            if mean is None or mean <= 0:
                unmatched += 1
                continue
            matched.append((g, label, team, home, away, player, market, offers, mean))
            if market in bm.ZERO_CATCH_MARKETS:
                p0 = bm.zero_catch_prob(_projected_mean(stats, "player_receptions"))
                if p0 is not None:
                    _zero_catch[normalize_name(player)] = p0
            elif market == "player_rush_yds":
                p0 = bm.zero_rush_prob(mean)
                if p0 is not None:
                    _zero_rush[normalize_name(player)] = p0
    espn_means = {(player, market): _projected_mean(espn[normalize_name(player)], market)
                  for *_, player, market, offers, mean in matched if normalize_name(player) in espn}

    # Anytime TD de-vig: each game's implied scoring rates scaled to what its
    # Vegas total supports; partial prop lists use the slate's median scale.
    td_scales: Dict[str, Optional[float]] = {}
    for g, event in fetched:
        if event:
            implied = [p for (_, m), offers in _group_offers(event).items() if m == "player_anytime_td"
                       for p in [_td_implied(_td_yes_prices(offers["books"]))] if p is not None]
            td_scales[g["id"]] = bm.td_rate_scale(implied, _consensus_total(g))
    slate_td_scale = bm.median(v for v in td_scales.values() if v is not None)
    td_scales = {k: (v if v is not None else slate_td_scale) for k, v in td_scales.items()}

    # Center each market's projections on the market across the slate
    # (betting_model.fit_projection_scale) before pricing anything.
    centers: Dict[str, List[Tuple[float, float]]] = {}
    for g, *_, player, market, offers, mean in matched:
        c = market_center(market, offers, td_scales.get(g["id"]))
        if c is not None:
            centers.setdefault(market, []).append((mean, c, _p_zero(player, market)))
    scales = {m: await asyncio.to_thread(bm.fit_projection_scale, m, pairs) for m, pairs in centers.items()}
    espn_centers: Dict[str, List[Tuple[float, float]]] = {}
    for g, *_, player, market, offers, mean in matched:
        c = market_center(market, offers, td_scales.get(g["id"]))
        e = espn_means.get((player, market))
        if c is not None and e:
            espn_centers.setdefault(market, []).append((e, c, _p_zero(player, market)))
    espn_scales = {m: await asyncio.to_thread(bm.fit_projection_scale, m, pairs) for m, pairs in espn_centers.items()}

    uploaded = await prizepicks_board.load_recent()
    # Kept so a logged entry's picks can be priced the same way (snapshot_leg).
    _pricing_context["nfl"] = {"matched": matched, "week": int(week), "scales": scales, "td_scales": td_scales,
                               "espn_means": espn_means, "espn_scales": espn_scales}

    player_props: List[Dict[str, Any]] = []
    for g, label, team, home, away, player, market, offers, mean in matched:
        rec = evaluate_player_prop(player, market, offers, mean, f"{week}|{player}|{market}",
                                   scales.get(market, 1.0), td_scales.get(g["id"]),
                                   espn_means.get((player, market)), espn_scales.get(market, 1.0))
        if rec:
            rec.update(game=label, kickoff=g.get("commence_time"), team=team, home=home, away=away)
            player_props.append(rec)

    _positions.update({normalize_name(f"{p.get('first_name', '')} {p.get('last_name', '')}"): p["position"]
                       for p in ((r.get("player") or {}) for r in rows) if p.get("position")})
    sleeper_pts, espn_pts = _team_points(rows, espn)
    models = game_models(games, sleeper_pts, espn_pts, win_probs)
    game_props = [
        {**rec, "home": _team(g.get("home_team")), "away": _team(g.get("away_team"))}
        for g in games for rec in evaluate_game(g, models.get(g["id"]))
    ]
    combos = [c for g in games for c in [game_combos(g, models.get(g["id"]))] if c]
    filled = fill_card(player_props + game_props, await _staked_keys(season, int(week)))
    try:  # pregame weather forecasts, logged for the wind-unders test (game_weather.py)
        from app.services.game_weather import record_forecasts
        await record_forecasts(season, int(week))
    except Exception as e:  # noqa: BLE001 - logging must never break the board
        logger.warning("Recording forecasts failed: %s", e)
    try:  # closing line: the latest market for every pick not yet started
        from app.services.betting_tracking import update_closing
        await _db_write_retry(update_closing, season, int(week), player_props + game_props)
    except Exception as e:  # noqa: BLE001 - tracking must never break the board
        logger.warning("Updating closing lines failed: %s", e)
    try:
        from app.services import watch_alerts
        await asyncio.to_thread(watch_alerts.check, player_props + game_props, season, int(week))
    except Exception as e:  # noqa: BLE001 - alerts must never break the board
        logger.warning("Checking watch alerts failed: %s", e)
    try:
        await _db_write_retry(record_board, season, int(week), player_props + game_props)
    except Exception as e:  # noqa: BLE001 - tracking must never break the board
        logger.warning("Recording betting board failed: %s", e)

    prizepicks = (price_uploaded_board(uploaded, matched, int(week), scales, td_scales, espn_means, espn_scales)
                  if uploaded else {**prizepicks_pairs(player_props), "source": "odds_api",
                                    "stacks": correlated_stacks([{**p, "odds_type": "standard"} for p in player_props
                                                                 if p.get("prizepicks") and not p.get("projection_outlier")]),
                                    "most_likely": most_likely([{**p, "odds_type": "standard"} for p in player_props
                                                                if p.get("prizepicks") and not p.get("projection_outlier")])})
    try:
        await asyncio.to_thread(record_board, season, int(week), [{**p, "type": "pp_leg"}
                                                                   for p in prizepicks["most_likely"]["picks"]])
    except Exception as e:  # noqa: BLE001 - tracking must never break the board
        logger.warning("Recording most-likely picks failed: %s", e)
    try:
        from app.services import tracked_entries
        await asyncio.to_thread(tracked_entries.record, season, int(week),
                                tracked_entries.tickets_from_board(prizepicks, prizepicks.get("most_likely")))
    except Exception as e:  # noqa: BLE001 - tracking must never break the board
        logger.warning("Recording suggested tickets failed: %s", e)

    def ranked(recs):
        # Bets first, then the watch list, then the rest; stale-projection
        # rows last -- their "EV" is the stale projection talking.
        return sorted(recs, key=lambda r: (-r["units"], not r.get("watch"), bool(r.get("projection_outlier")), -r["ev"]))

    board = {
        "available": True,
        "week": week,
        "season": season,
        "generated_at": now.isoformat(),
        # Picks for games under way, as priced before kickoff (betting_tracking.live_picks).
        "live": live,
        "player_props": ranked(player_props),
        "game_props": ranked(game_props),
        # The uploaded PrizePicks board when there's a recent one, else the
        # Odds API's PrizePicks standard lines.
        "prizepicks": prizepicks,
        "most_likely": prizepicks["most_likely"],
        "projection_scale": scales,
        "espn_projection_scale": espn_scales,
        "game_combos": combos,
        "watch_count": sum(1 for r in player_props + game_props if r.get("watch")),
        "recommended_count": sum(1 for r in player_props + game_props if r["units"] > 0),
        "fill_count": filled,
        "evaluated": {"player_props": len(player_props), "games": len(games), "props_without_projection": unmatched},
        "games_without_props": games_without_props,
        "credits_remaining": await odds_service.credits_remaining_async(),
        "sources": {"odds": odds_service.SOURCE,
                    "projections": "Sleeper (RotoWire) weekly projections; ESPN weekly projections as a cross-check"},
        "method": METHOD,
        "disclaimer": DISCLAIMER,
    }
    _board_cache["board"] = (time.monotonic(), board)
    return board


# ---------------------------------------------------------------------------
# College football
# ---------------------------------------------------------------------------
# What exists for college (checked 2026-10-07): The Odds API has every FBS
# game's spreads/totals (one call) and player props from FanDuel (plus
# PrizePicks' lines) at ~4 credits per game; ESPN's matchup predictor covers
# most FBS games; neither Sleeper nor ESPN fantasy projects college players.
# So spreads get ESPN's predictor as the model, totals are market-only, and
# PrizePicks college props are priced against the books alone -- an edge
# shows only where PrizePicks' line is off the books'. Props are fetched only
# for games on the user's uploaded college board, at most CFB_PROP_GAME_CAP.
CFB_PROP_GAME_CAP = 10
# Shelved 2026-10-07 (founder's call): college props cost ~4 credits per game
# with this month's budget nearly gone, and game lines are the stronger part
# of the college data. The pricing below is built and tested; flip this to
# re-enable it (the upload endpoint then accepts college boards again).
CFB_PROPS_ENABLED = False
CFB_DETAIL = "Upload today's PrizePicks college board to price college player props."
CFB_METHOD = (
    "College spreads and totals: the de-vigged consensus of seven sportsbooks is the price, and a bet shows only "
    "when a book you can use is off that consensus by the edge bar (line shopping). ESPN's matchup predictor is "
    "shown for reference but gets no weight: over the 2025 season it carried no information beyond the line. "
    "PrizePicks college props: priced against "
    "the sportsbooks' own lines (FanDuel mostly) -- no player projections exist for college, so a pick only "
    "rates well when PrizePicks' line is easier than the books'. No units on anytime-TD longshots (under a 10% fair chance). Stakes are quarter-Kelly, capped at 3 units."
)


def _market_leg(line: float, market: str, fair_over: Dict[float, float], sides, seed: str,
                p_zero: Optional[float] = None, player: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """PrizePicks leg priced from the books alone (no projection): the books'
    fair P(over) at the nearest line, shifted to PrizePicks' number along a
    simulated distribution centered on the books' 50% line."""
    center = min(fair_over, key=lambda pt: abs(fair_over[pt] - 0.5))
    samples = bm.simulate_stat(market, max(center, 0.5), seed, p_zero=p_zero)
    nearest = min(fair_over, key=lambda pt: abs(pt - line))
    over, push = bm.prob_over(samples, line)
    if abs(line - nearest) > 0.15 * max(nearest, 1.0):
        p_over = _books_chance(market, player, nearest, fair_over[nearest], line)  # far line: see _prizepicks_leg
    else:
        p_over = min(0.99, max(0.01, fair_over[nearest] + over - bm.prob_over(samples, nearest)[0]))
    p_under = max(0.0, 1 - p_over - push)
    if not set(sides) & {"over", "under"}:
        return None
    more = (p_over >= p_under and "over" in sides) or "under" not in sides
    p = p_over if more else p_under
    return {"line": line, "side": "More" if more else "Less", "p_win": round(p, 4), "p_push": round(push, 4),
            "model_prob": None, "market_prob": round(p, 4), "book_line": nearest,
            "espn_prob": None, "espn_agrees": None}


async def price_cfb_prizepicks(uploaded: Dict[str, Any], games: List[Dict[str, Any]]) -> Dict[str, Any]:
    from collections import Counter
    from app.services.espn_game_predictor import cfb_team_key

    lines = uploaded.get("lines") or []
    on_board = Counter(cfb_team_key(l.get("team_full")) for l in lines if l.get("team_full"))

    def weight(g):
        return on_board[cfb_team_key(g.get("home_team"))] + on_board[cfb_team_key(g.get("away_team"))]

    picked = sorted((g for g in games if weight(g) > 0), key=lambda g: -weight(g))[:CFB_PROP_GAME_CAP]
    sem = asyncio.Semaphore(_PROP_CONCURRENCY)

    async def props_for(g):
        async with sem:
            return g, await odds_service.get_event_props(g["id"], g.get("commence_time"), odds_service.NCAAF)

    index: Dict[Tuple[str, str], Tuple[Dict[str, Any], Dict[str, Any]]] = {}
    for g, event in await asyncio.gather(*(props_for(g) for g in picked)):
        for (player, market), offers in _group_offers(event or {}).items():
            index[(normalize_name(player), market)] = (g, offers)

    priced, unmatched = [], 0
    for line in lines:
        hit = index.get((normalize_name(line["player"]), line["market"]))
        if not hit:
            unmatched += 1
            continue
        g, offers = hit
        market = line["market"]
        sides = line.get("allowed") or ["over", "under"]
        if market == "player_anytime_td":
            p = _td_market_prob(_td_yes_prices(offers["books"]), None)
            if p is None or line["line"] != 0.5 or "over" not in sides:
                continue
            leg = {"line": 0.5, "side": "More", "p_win": round(p, 4), "p_push": 0.0, "model_prob": None,
                   "market_prob": round(p, 4), "book_line": None, "espn_prob": None, "espn_agrees": None}
        else:
            fair = _fair_over(offers["books"])
            leg = _market_leg(line["line"], market, fair, sides, f"cfb|{line['player']}|{market}") if fair else None
        if not leg:
            continue
        priced.append({"player": line["player"], "team": line.get("team_full") or line.get("team"),
                       "game": f"{g.get('away_team')} @ {g.get('home_team')}", "kickoff": g.get("commence_time"),
                       "market": market, "market_label": MARKET_LABELS[market], "projection": None,
                       "espn_projection": None, "odds_type": line.get("odds_type", "standard"), "prizepicks": leg})

    section = prizepicks_pairs([p for p in priced if p["odds_type"] == "standard"])

    def ranked(kind):
        rows = sorted((p for p in priced if p["odds_type"] == kind), key=lambda p: -p["prizepicks"]["p_win"])
        return [{k: v for k, v in p.items() if k != "prizepicks"} | p["prizepicks"] for p in rows[:25]]

    return {**section, "source": "upload", "uploaded_at": uploaded.get("uploaded_at"),
            "lines_priced": len(priced), "lines_unmatched": unmatched, "games_with_props": len(picked),
            "goblins": ranked("goblin"), "demons": ranked("demon"), "board_lines": board_lines(priced)}


def _board_week(games: List[Dict[str, Any]], season: int) -> Optional[int]:
    """The NFL week of the board's first game; None outside the regular season."""
    first = min((g.get("commence_time") or "" for g in games), default="")
    return odds_service.nfl_week_of(first, season) if first else None


async def build_cfb_board(force: bool = False) -> Dict[str, Any]:
    """College football board: game lines + combos (ESPN predictor as the
    spread model) and, with an uploaded college PrizePicks board, PrizePicks
    picks priced against the books. Game lines are recorded in bet_picks as
    kind "cfb_game" and graded from ESPN's college scoreboard."""
    from app.services.espn_game_predictor import cfb_team_key, fetch_cfb_home_win_probs

    cached = _board_cache.get("cfb")
    if cached and not force and time.monotonic() - cached[0] < _BOARD_TTL_SECONDS:
        return cached[1]
    async with _build_lock("cfb"):
        cached = _board_cache.get("cfb")
        if cached and time.monotonic() - cached[0] < (5 if force else _BOARD_TTL_SECONDS):
            return cached[1]
        board = await _build_cfb_board_now()
    await _store_board("cfb", board)
    return board


async def _build_cfb_board_now() -> Dict[str, Any]:
    from app.services.espn_game_predictor import cfb_team_key, fetch_cfb_home_win_probs
    from app.core.config import settings
    if not settings.ODDS_API_KEY:
        return {"available": False, "sport": "cfb", "detail": "Betting odds aren't configured (ODDS_API_KEY is not set).",
                "disclaimer": DISCLAIMER}
    now = datetime.now(timezone.utc)
    games = [g for g in odds_service.this_week(await odds_service.get_game_lines(odds_service.NCAAF), now)
             if g.get("commence_time", "") > now.strftime("%Y-%m-%dT%H:%M:%SZ")]
    if not games:
        return {"available": False, "sport": "cfb", "detail": "No college lines available right now.", "disclaimer": DISCLAIMER}
    win_probs = await fetch_cfb_home_win_probs()
    sds = (bm.CFB_SPREAD_SD, bm.CFB_TOTAL_SD)
    models = {g["id"]: {"margin": bm.margin_from_win_prob(win_probs[cfb_team_key(g["home_team"])], bm.CFB_SPREAD_SD)}
              for g in games if cfb_team_key(g.get("home_team")) in win_probs}
    game_props = [{**rec, "home": g.get("home_team"), "away": g.get("away_team")}
                  for g in games for rec in evaluate_game(g, models.get(g["id"]), sds,
                                                          bm.CFB_MODEL_WEIGHT, bm.CFB_MAX_UNITS)]
    combos = [c for g in games for c in [game_combos(g, models.get(g["id"]), sds, bm.CFB_MODEL_WEIGHT)] if c]
    # College lines are tracked under the NFL betting week (see below).
    state = await sleeper_service.get_nfl_state()
    week = state.get("week") if isinstance(state, dict) else None
    season = int(state.get("season") or now.year) if isinstance(state, dict) else now.year
    week = _board_week(games, season) or week
    filled = fill_card(game_props, await _staked_keys(season, int(week)) if week else frozenset(), kind="cfb_game")
    if week:
        try:
            from app.services.betting_tracking import update_closing
            await _db_write_retry(update_closing, season, int(week), game_props, "cfb_game")
        except Exception as e:  # noqa: BLE001
            logger.warning("Updating college closing lines failed: %s", e)
        try:
            from app.services import watch_alerts
            await asyncio.to_thread(watch_alerts.check, game_props, season, int(week), "cfb_game")
        except Exception as e:  # noqa: BLE001 - alerts must never break the board
            logger.warning("Checking college watch alerts failed: %s", e)
    uploaded = await prizepicks_board.load_recent("NCAAFB") if CFB_PROPS_ENABLED else None
    prizepicks = (await price_cfb_prizepicks(uploaded, games) if uploaded
                  else {"source": None, "detail": CFB_DETAIL, "pairs": [], "legs": [], "positive_ev_pairs": 0,
                        "payout": bm.POWER_PLAY_2_PRICE / 100 + 1, "breakeven_leg": round(bm.POWER_PLAY_2_BREAKEVEN, 4)})
    board = {
        "available": True,
        "sport": "cfb",
        "generated_at": now.isoformat(),
        "player_props": [],
        "game_props": sorted(game_props, key=lambda r: (-r["units"], not r.get("watch"), -r["ev"])),
        "game_combos": combos,
        "prizepicks": prizepicks,
        "recommended_count": sum(1 for r in game_props if r["units"] > 0),
        "fill_count": filled,
        "watch_count": sum(1 for r in game_props if r.get("watch")),
        "evaluated": {"player_props": prizepicks.get("lines_priced", 0), "games": len(games), "props_without_projection": 0},
        "games_modeled": len(models),
        "games_without_props": [],
        "credits_remaining": await odds_service.credits_remaining_async(),
        "sources": {"odds": odds_service.SOURCE, "projections": "ESPN matchup predictor (spreads); sportsbook lines (props)"},
        "method": CFB_METHOD,
        "disclaimer": DISCLAIMER,
    }
    # Track college game lines like NFL ones (kind "cfb_game"), filed under
    # the NFL betting week so the Results page groups them with that week.
    if week:
        try:
            await asyncio.to_thread(record_board, season, int(week), [{**r, "type": "cfb_game"} for r in game_props])
        except Exception as e:  # noqa: BLE001 - tracking must never break the board
            logger.warning("Recording college board failed: %s", e)
    _board_cache["cfb"] = (time.monotonic(), board)
    return board


def snapshot_leg(leg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """What the engine says about one pick of a user's entry (user_entries),
    from the last NFL board build: the books-only hit chance, the blended
    model's, and the projections. None when the books don't price that
    player and stat this week (the pick is still logged and graded)."""
    ctx = _pricing_context.get("nfl")
    if not ctx:
        return None
    m = next((x for x in ctx["matched"] if normalize_name(x[5]) == normalize_name(leg["player"]) and x[6] == leg["market"]), None)
    if not m:
        return None
    g, _label, team, _home, _away, player, market, offers, mean = m
    seed = f"{ctx['week']}|{player}|{market}"
    model_mean = mean * ctx["scales"].get(market, 1.0)
    samples = _sim(market, model_mean, seed, player)
    espn_mean = ctx["espn_means"].get((player, market))
    esamp = (_sim(market, espn_mean * ctx["espn_scales"].get(market, 1.0), f"{seed}|espn", player)
             if espn_mean and espn_mean > 0 else None)
    side = "over" if leg["side"] == "More" else "under"
    if market == "player_anytime_td":
        p_mkt = _td_market_prob(_td_yes_prices(offers["books"]), ctx["td_scales"].get(g["id"]))
        if p_mkt is None:
            return None
        p_model = bm.blend(float((samples >= 1).mean()), p_mkt)
        books, model = (p_mkt, p_model) if side == "over" else (1 - p_mkt, 1 - p_model)
        center, outlier = None, bm.projection_outlier(market, model_mean, market_td_prob=p_mkt)
    else:
        fair = _fair_over(offers["books"])
        if not fair:
            return None
        books = _market_leg(leg["line"], market, fair, [side], f"entry|{seed}", _p_zero(player, market), player)["p_win"]
        model = _prizepicks_leg(leg["line"], samples, fair, esamp, sides={side}, market=market, player=player)["p_win"]
        center = min(fair, key=lambda pt: abs(fair[pt] - 0.5))
        outlier = bm.projection_outlier(market, model_mean, market_line=center)
    return {
        "team": team,
        "books_prob": round(float(books), 4),
        "model_prob": round(float(model), 4),
        "sleeper_projection": round(mean, 1),
        "espn_projection": round(espn_mean, 1) if espn_mean else None,
        "books_line": center,
        "stale_projection": bool(outlier),
        # The case the founder asked about: projections far from the books
        # (Irving 75-78 vs a 57.5 line). Graded results show who was right.
        "projections_disagree": bool(outlier or abs(model - books) >= 0.05),
        "engine_version": bm.ENGINE_VERSION,
    }
