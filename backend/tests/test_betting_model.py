"""betting_model math and betting_service pricing (no network)."""
import math
import pytest

import numpy as np

from app.services import betting_model as bm
from app.services.betting_service import evaluate_game, evaluate_player_prop


def test_odds_conversion_and_devig():
    assert bm.american_to_decimal(-110) == 1 + 100 / 110
    assert bm.american_to_decimal(150) == 2.5
    over, under = bm.devig_pair(-110, -110)
    assert math.isclose(over, 0.5) and math.isclose(over + under, 1)
    over, _ = bm.devig_pair(-150, 130)
    assert 0.57 < over < 0.59  # 0.6 and 0.435 implied, normalized


def test_ev_and_kelly_units():
    assert math.isclose(bm.ev(0.5, -110), 0.5 * (100 / 110) - 0.5)
    assert bm.kelly_units(0.5, -110) == 0.0          # no edge at a fair coin flip
    assert bm.kelly_units(0.55, -110) == 1.0         # f=5.5%, quarter -> 1.4u, floor to 1.0
    assert bm.kelly_units(0.80, 100) == bm.MAX_UNITS  # capped
    assert bm.confidence_label(3.0) == "high" and bm.confidence_label(0.5) == "lean"


def test_simulation_is_reproducible_and_centered():
    a = bm.simulate_stat("player_reception_yds", 60.0, "seed")
    b = bm.simulate_stat("player_reception_yds", 60.0, "seed")
    assert np.array_equal(a, b)
    assert 55 < a.mean() < 65
    over, push = bm.prob_over(bm.simulate_stat("player_receptions", 5.0, "s"), 5.0)
    assert push > 0  # whole-number line on a count stat can push


def test_projection_outlier_bounds():
    assert bm.projection_outlier("player_rush_yds", 38.0, market_line=70.5)       # 46% off
    assert not bm.projection_outlier("player_rush_yds", 60.0, market_line=70.5)   # 15% off
    assert not bm.projection_outlier("player_rush_yds", 8.0, market_line=11.5)    # floor: 3.5/20
    assert bm.projection_outlier("player_anytime_td", 0.36, market_td_prob=0.14)  # 2.4x market rate
    assert not bm.projection_outlier("player_anytime_td", 0.45, market_td_prob=0.33)


def _offers(point, over, under, extra_books=()):
    books = {"draftkings": {point: {"Over": over, "Under": under}}}
    for name, pt, o, u in extra_books:
        books[name] = {pt: {"Over": o, "Under": u}}
    return {"books": books, "prizepicks": None}


def test_player_prop_needs_model_agreement_and_sane_projection():
    # Projection clearly above the line: over is the pick, model agrees.
    # (Not 72 vs 60.5: receiving yards are right-skewed, so a 72-yard mean
    # has a median near 59 and that line is fair -- the simulation knows.)
    rec = evaluate_player_prop("WR One", "player_reception_yds", _offers(60.5, -110, -110), 80.0, "t1")
    assert rec["side"] == "Over" and rec["model_prob"] > rec["market_prob"]
    assert not rec["projection_outlier"]

    # Projection far off the market: flagged, never sized.
    rec = evaluate_player_prop("WR Two", "player_reception_yds", _offers(60.5, -110, -110), 20.0, "t2")
    assert rec["projection_outlier"] and rec["units"] == 0.0


def test_game_edges_only_from_off_market_books():
    def book(key, home_spread, total, spread_price=-110):
        return {"key": key, "markets": [
            {"key": "spreads", "outcomes": [{"name": "Dallas Cowboys", "point": home_spread, "price": spread_price},
                                            {"name": "Tampa Bay Buccaneers", "point": -home_spread, "price": -110}]},
            {"key": "totals", "outcomes": [{"name": "Over", "point": total, "price": -110},
                                           {"name": "Under", "point": total, "price": -110}]},
        ]}
    game = {"id": "g1", "home_team": "Dallas Cowboys", "away_team": "Tampa Bay Buccaneers",
            "commence_time": "2026-10-09T00:15:00Z",
            "bookmakers": [book("draftkings", -7.0, 47.5), book("fanduel", -7.0, 47.5), book("hardrockbet", -7.0, 47.5)]}
    recs = evaluate_game(game)
    assert {r["market"] for r in recs} == {"spread", "total"}
    assert all(r["units"] == 0.0 for r in recs)  # everyone agrees at -110: no edge

    # One book hangs DAL -7 at +130 while consensus is -110: that's a real price edge.
    game["bookmakers"][2] = book("hardrockbet", -7.0, 47.5, spread_price=130)
    spread = next(r for r in evaluate_game(game) if r["market"] == "spread")
    assert spread["book"] == "Hard Rock Bet" and spread["units"] > 0


def test_board_rows_are_plain_json():
    import json
    rec = evaluate_player_prop("WR Three", "player_anytime_td",
                               {"books": {"draftkings": {None: {"Yes": 250.0}}}, "prizepicks": None}, 0.4, "t3")
    json.dumps(rec)  # numpy scalars would raise here (and 500 the API)
    assert isinstance(rec["projection_outlier"], bool)


def test_low_volume_yardage_is_noisier():
    assert bm.yards_cv("player_rush_yds", 12.0) > 1.5 * bm.yards_cv("player_rush_yds", 70.0)
    assert bm.yards_cv("player_rush_yds", 0.5) == bm.MAX_YARDS_CV


def test_joint_prob_copula():
    assert bm.joint_prob(0.6, 0.6, 0.0) == 0.36
    assert math.isclose(bm.joint_prob(0.5, 0.5, 0.5), 1 / 3, abs_tol=1e-4)  # closed form: 1/4 + asin(rho)/2pi
    assert bm.joint_prob(0.6, 0.6, 0.45) > 0.36 > bm.joint_prob(0.6, 0.6, -0.2)
    assert bm.leg_correlation("player_reception_yds", "player_pass_yds", True, True) == 0.38
    assert bm.leg_correlation("player_pass_yds", "player_reception_yds", False, False) == 0.0
    # A prop vs its own game's total, either team; proxies borrow their core market.
    assert bm.leg_correlation("game_total", "player_pass_yds", True, False) == 0.40
    assert bm.leg_correlation("player_pass_completions", "game_total", True, True) == 0.40
    assert bm.leg_correlation("player_reception_yds", "game_total", True, False) == 0.16
    assert bm.leg_correlation("player_anytime_td", "game_total", True, False) == 0.0  # not measured
    assert bm.leg_correlation("game_total", "game_total", True, False) == 0.0
    assert bm.leg_correlation("game_total", "player_pass_yds", False, False) == 0.0


def test_prizepicks_leg_uses_market_at_prizepicks_number():
    from app.services.betting_service import prizepicks_pairs
    offers = _offers(60.5, -110, -110)
    offers["prizepicks"] = 52.5  # well under the books' 60.5: More is the side
    rec = evaluate_player_prop("WR One", "player_reception_yds", offers, 60.0, "pp1")
    leg = rec["prizepicks"]
    assert leg["side"] == "More" and leg["book_line"] == 60.5
    assert leg["market_prob"] > 0.5 and leg["p_win"] > 0.5

    def prop(player, team, market, side, p):
        return {"player": player, "team": team, "game": "BUF @ KC", "market": market, "market_label": market,
                "projection": 1.0, "prizepicks": {"line": 1.5, "side": side, "p_win": p, "p_push": 0.0,
                                                    "model_prob": p, "market_prob": p, "book_line": 1.5}}
    props = [
        prop("QB", "KC", "player_pass_yds", "More", 0.6),
        prop("WR", "KC", "player_reception_yds", "More", 0.6),  # QB's teammate: PrizePicks won't allow the pair
        prop("OPP QB", "BUF", "player_pass_yds", "More", 0.6),
        prop("RB", "BUF", "player_rush_yds", "Less", 0.45),     # under 50%: not a leg
    ]
    out = prizepicks_pairs(props)
    teams = [{l["team"] for l in r["legs"]} for r in out["pairs"]]
    assert teams and all(len(t) == 2 for t in teams)            # never two players from one team
    assert all("RB" not in {l["player"] for l in r["legs"]} for r in out["pairs"])
    shootout = next(r for r in out["pairs"] if {l["player"] for l in r["legs"]} == {"QB", "OPP QB"})
    assert shootout["correlation"] == 0.08 and shootout["joint_prob"] > shootout["independent_prob"]


def test_slate_centering_removes_systematic_projection_bias():
    # Lines at the projected mean: right-skewed yardage puts the median below
    # the mean, so the uncentered model leans Under on every prop; the fitted
    # scale brings the median prop back to 50%.
    pairs = [(p, p + 0.5) for p in (30, 42, 55, 61, 70, 77, 85, 96, 104)]
    k = bm.fit_projection_scale("player_reception_yds", pairs)
    assert k > 1.0
    median_over = np.median([bm.prob_over(bm.simulate_stat("player_reception_yds", p * k, f"c{i}"), line)[0]
                             for i, (p, line) in enumerate(pairs)])
    assert abs(median_over - 0.5) < 0.03
    assert bm.fit_projection_scale("player_reception_yds", pairs[:3]) == 1.0  # too few props: untouched
    # Anytime TD: projections at half the market-implied scoring rate -> scale ~2.
    td = [(0.2, 1 - math.exp(-0.4))] * 10
    assert math.isclose(bm.fit_projection_scale("player_anytime_td", td), 1.6)  # clipped at the bound


def test_anytime_td_devig_uses_game_total():
    # 20 players at 30% each imply ~7.1 TDs; a 45-point total supports ~4.5.
    scale = bm.td_rate_scale([0.30] * 20, 45.0)
    assert 0.6 < scale < 0.7
    fair = bm.td_fair_prob(0.30, scale)
    # A 30% price is really ~25% (raw 25-35% hit 25.6% on 2025 real lines);
    # without TD_RATE_CALIBRATION the totals scale alone said ~21%.
    assert 0.24 < fair < 0.27
    # Never above the books' raw price, however loose the game scale.
    assert bm.td_fair_prob(0.30, 0.95) == pytest.approx(0.30)
    assert bm.td_rate_scale([0.30] * 5, 45.0) is None   # partial prop list: no game estimate
    assert bm.td_rate_scale([0.30] * 20, None) is None  # no total
    assert bm.td_fair_prob(0.30, None) < 0.30           # fallback still removes a hold


# DraftKings' Over +120 is off a -110/-110 consensus: a price edge on the books' own chance.
_OFF_MARKET = _offers(60.5, +120, -140, extra_books=(("fanduel", 60.5, -110, -110), ("betmgm", 60.5, -110, -110)))


def test_espn_must_agree_before_units():
    # Sleeper above the line (not far enough to be an outlier): Over gets units on its own...
    rec = evaluate_player_prop("WR One", "player_reception_yds", _OFF_MARKET, 80.0, "x1")
    assert rec["side"] == "Over" and rec["units"] > 0 and "espn_agrees" not in rec
    # ...but not when ESPN projects him under the line.
    rec = evaluate_player_prop("WR One", "player_reception_yds", _OFF_MARKET, 80.0, "x1",
                               espn_projection=40.0)
    assert rec["espn_agrees"] is False and rec["units"] == 0.0
    assert rec["espn_projection"] == 40.0
    rec = evaluate_player_prop("WR One", "player_reception_yds", _OFF_MARKET, 80.0, "x1",
                               espn_projection=80.0)
    assert rec["espn_agrees"] is True and rec["units"] > 0


def test_prop_bet_needs_a_fair_price_on_the_books_chance():
    # Same projection, but the only book's +120 is worse than its own fair
    # chance (43.7% de-vigged -> -3.9% on the books' number): the edge would
    # rest on the model alone, so no units; it stays on the watch list.
    rec = evaluate_player_prop("WR One", "player_reception_yds", _offers(60.5, +120, -140), 80.0, "x1")
    assert rec["side"] == "Over" and rec["ev"] >= bm.MIN_EV
    assert rec["book_ev"] < 0 and rec["model_only"] and rec["units"] == 0.0
    assert rec["watch"] and rec["bet_at"] is not None
    # The alert price is the stricter of the two bars: fair on the books' chance.
    assert bm.ev(rec["market_prob"], rec["bet_at"]) >= bm.PROP_MIN_BOOK_EV - 1e-9
    # With the price edge, a bet's min_price also keeps the price fair.
    rec = evaluate_player_prop("WR One", "player_reception_yds", _OFF_MARKET, 80.0, "x1")
    assert rec["book_ev"] > 0 and not rec.get("model_only") and rec["units"] > 0
    assert bm.ev(rec["market_prob"], rec["min_price"]) >= bm.PROP_MIN_BOOK_EV - 1e-9


def test_prizepicks_pairs_skip_legs_espn_disagrees_with():
    from app.services.betting_service import prizepicks_pairs

    def prop(player, agrees):
        # One team per player: PrizePicks needs two different teams.
        return {"player": player, "team": player, "game": "BUF @ KC", "market": "player_rush_yds", "market_label": "",
                "projection": 1.0, "prizepicks": {"line": 1.5, "side": "More", "p_win": 0.6, "p_push": 0.0,
                                                    "model_prob": 0.6, "market_prob": 0.55, "book_line": 1.5,
                                                    "espn_prob": None, "espn_agrees": agrees}}
    out = prizepicks_pairs([prop("A", True), prop("B", None), prop("C", False)])
    assert [{l["player"] for l in r["legs"]} for r in out["pairs"]] == [{"A", "B"}]


def test_hit_count_distribution_and_entry_ev():
    dist = bm.hit_count_distribution([0.5, 0.5, 0.5])
    assert np.allclose(dist, [0.125, 0.375, 0.375, 0.125])
    # 3-pick Power at 6x with 55% legs is about break-even (0.55^3 * 6 = 0.998).
    assert abs(bm.entry_ev(bm.hit_count_distribution([0.55] * 3), {3: 6.0})) < 0.01
    # Positive same-game correlation raises P(all hit).
    corr = np.array([[1, 0.4, 0], [0.4, 1, 0], [0, 0, 1.0]])
    assert bm.hit_count_distribution([0.55] * 3, corr)[3] > 0.55 ** 3


def test_prizepicks_entries_respect_rules():
    from app.services.betting_service import prizepicks_entries

    def leg(player, team, game, p):
        return {"player": player, "team": team, "game": game, "market": "player_rush_yds", "market_label": "",
                "side": "More", "line": 50.5, "p_win": p}
    legs = [leg("A", "KC", "BUF @ KC", 0.6), leg("B", "KC", "BUF @ KC", 0.6), leg("C", "KC", "BUF @ KC", 0.6),
            leg("D", "BUF", "BUF @ KC", 0.55), leg("E", "SF", "SF @ SEA", 0.55)]
    entries = prizepicks_entries(legs)
    assert entries and {e["size"] for e in entries} <= {2, 3, 4, 5}
    for e in entries:
        assert len({l["team"] for l in e["legs"]}) >= 2
        assert len({l["player"] for l in e["legs"]}) == e["size"]


def test_worst_price_is_the_min_ev_cutoff():
    # 55% at even money: EV +10%. The cutoff price leaves exactly MIN_EV.
    cut = bm.worst_price(0.55)
    assert cut is not None and cut < 100
    assert bm.ev(0.55, cut) >= bm.MIN_EV - 1e-9
    assert bm.ev(0.55, cut - 1) < bm.MIN_EV + 0.002     # one cent worse is (about) at/below the bar
    assert bm.price_offer(0.55, 100)["min_price"] == cut
    assert bm.price_offer(0.50, -110)["min_price"] is None   # no bet, no cutoff


def test_calibration_knobs_default_to_current_behavior():
    # Empty overrides: same draws as the single global setting.
    assert bm.projection_error("player_reception_yds") == bm.PROJECTION_ERROR
    assert not bm.DUD_PROB
    rng = np.random.default_rng(0)
    x = rng.gamma(4.0, 15.0, 50_000)
    assert bm.apply_duds(x, np.full_like(x, 60.0), 0.0, rng) is x
    # With duds on, the mean is preserved and the low tail gets heavier.
    m = np.full_like(x, 60.0)
    y = bm.apply_duds(x, m, 0.08, np.random.default_rng(1))
    assert abs(y.mean() - x.mean()) / x.mean() < 0.02
    assert np.mean(y < 10) > np.mean(x < 10)


# --- 2026-10-07 model review (evidence: docs/guides/BETTING_GUIDE.md section 9) ---

def _spread_game(spreads):
    """One NFL game; spreads = [(book, DAL home spread, DAL price, TB price)]."""
    return {"id": "kn", "home_team": "Dallas Cowboys", "away_team": "Tampa Bay Buccaneers",
            "commence_time": "2026-10-09T00:15:00Z",
            "bookmakers": [{"key": k, "markets": [
                {"key": "spreads", "outcomes": [{"name": "Dallas Cowboys", "point": pt, "price": hp},
                                                {"name": "Tampa Bay Buccaneers", "point": -pt, "price": ap}]},
                {"key": "totals", "outcomes": [{"name": "Over", "point": 44.5, "price": -110},
                                               {"name": "Under", "point": 44.5, "price": -110}]}]}
                for k, pt, hp, ap in spreads]}


def test_key_numbers_price_the_half_point_around_3():
    p = bm.market_margin_pmf(-3.0)
    k = bm._MARGINS
    assert 0.07 < p[k == 3].sum() < 0.11              # real push rate at 3 is ~8-11%; a plain normal says 3%
    assert p[k > 2.5].sum() - p[k > 3.5].sum() > 0.07  # so -2.5 vs -3.5 is worth ~8 points of probability
    margin, _ = bm.simulate_game(-3.0, 44.0, "kn", key_numbers=True)
    assert 0.07 < float((margin == 3).mean()) < 0.11
    # Consensus DAL -3; one book hangs TB +3.5 at -110: the hook over 3 is a real edge.
    game = _spread_game([("draftkings", -3.0, -110, -110), ("fanduel", -3.0, -110, -110),
                         ("hardrockbet", -3.5, -110, -110)])
    spread = next(r for r in evaluate_game(game) if r["market"] == "spread")
    assert spread["book"] == "Hard Rock Bet" and spread["line"] == 3.5 and spread["units"] > 0


def test_nfl_game_model_has_no_weight():
    game = _spread_game([("draftkings", -7.0, -110, -110), ("fanduel", -7.0, -110, -110), ("hardrockbet", -7.0, -110, -110)])
    # A model that loves Dallas by 17 changes nothing: the price is the market's.
    for r in evaluate_game(game, {"margin": 17.0, "total": 60.0}):
        assert r["units"] == 0.0 and r["p_win"] == r["market_prob"]
        assert r["model_prob"] is not None  # still shown for reference


def test_cover_total_correlation_is_small():
    assert bm.COVER_TOTAL_RHO <= 0.05


def test_teammates_are_correlated_in_entries():
    from app.services.betting_service import prizepicks_entries

    def leg(player, team, market, side):
        return {"player": player, "team": team, "game": "BUF @ KC", "market": market, "side": side, "p_win": 0.55}
    other = {"player": "Far", "team": "SF", "game": "SF @ SEA", "market": "player_rush_yds", "side": "More", "p_win": 0.55}
    stack = [leg("QB", "KC", "player_pass_yds", "More"), leg("WR", "KC", "player_reception_yds", "More"), other]
    split = [leg("QB", "KC", "player_pass_yds", "More"), leg("WR", "KC", "player_reception_yds", "Less"), other]
    p_stack = next(e for e in prizepicks_entries(stack) if e["type"] == "power" and e["size"] == 3)["p_all"]
    p_split = next(e for e in prizepicks_entries(split) if e["type"] == "power" and e["size"] == 3)["p_all"]
    assert p_stack > 0.55 ** 3 + 0.02 and p_split < 0.55 ** 3 - 0.02


def test_espn_check_does_not_gate_passing_yards():
    from app.services.betting_service import _espn_check
    c = {"side": "Over", "line": 250.5, "market_prob": 0.5, "units": 1.0, "confidence": "lean"}
    espn_says_under = np.full(1000, 200.0)
    assert _espn_check(c, espn_says_under, "player_pass_yds")["units"] == 1.0
    assert _espn_check(c, espn_says_under, "player_reception_yds")["units"] == 0.0


def test_passing_bet_capped_when_espn_projects_other_side():
    from app.services.betting_service import SPLIT_PROJECTION_MAX_UNITS, _espn_check
    c = {"side": "Under", "line": 213.5, "market_prob": 0.5, "units": 3.0, "confidence": "strong"}
    espn_says_over = np.full(1000, 231.0)
    espn_says_under = np.full(1000, 190.0)
    capped = _espn_check(c, espn_says_over, "player_pass_yds")
    assert capped["units"] == SPLIT_PROJECTION_MAX_UNITS
    assert capped["confidence"] != "strong"
    assert _espn_check(c, espn_says_under, "player_pass_yds")["units"] == 3.0


def test_card_is_filled_to_three_picks():
    from app.services.betting_service import fill_card

    def rec(name, ev, units=0.0, **kw):
        return {"type": "player_prop", "player": name, "game": "G", "market": "player_rush_yds",
                "units": units, "confidence": "lean" if units else "none", "ev": ev, **kw}
    recs = [rec("Bet", 0.05, 1.0), rec("Watch", 0.01, watch=True), rec("Best", 0.02), rec("Neg", -0.02),
            rec("Stale", 0.30, projection_outlier=True)]
    assert fill_card(recs) == 2
    filled = {r["player"] for r in recs if r.get("card_fill")}
    assert filled == {"Watch", "Best"}  # watch list first, then EV; never a stale projection
    assert all(r["units"] == bm.FILL_UNITS and r["confidence"] == "fill" for r in recs if r.get("card_fill"))
    # A line already filled this week keeps its spot as prices move.
    recs = [rec("Watch", 0.01, watch=True), rec("Best", 0.02), rec("Neg", -0.02), rec("Kept", -0.05)]
    fill_card(recs, frozenset({("player_prop", "Kept", "player_rush_yds")}))
    assert {r["player"] for r in recs if r.get("card_fill")} == {"Kept", "Watch", "Best"}
    # Enough real bets: nothing is filled.
    assert fill_card([rec(f"B{i}", 0.05, 1.0) for i in range(3)]) == 0


def test_most_likely_picks_and_safest_pair():
    from app.services.betting_service import most_likely

    def row(player, team, game, p, odds_type="goblin", espn=None, market="player_rush_yds"):
        return {"player": player, "team": team, "game": game, "market": market, "market_label": "x",
                "odds_type": odds_type, "prizepicks": {"side": "More", "line": 30.5, "p_win": p, "espn_agrees": espn}}
    engine_against = row("F", "GB", "GB @ CHI", 0.85)
    engine_against["prizepicks"].update(model_prob=0.80, market_prob=0.87)
    out = most_likely([row("A", "KC", "BUF @ KC", 0.82), row("A", "KC", "BUF @ KC", 0.71, "standard"),
                       row("B", "KC", "BUF @ KC", 0.80), row("C", "SF", "SF @ SEA", 0.76),
                       row("D", "DAL", "TB @ DAL", 0.90, espn=False), row("E", "NYJ", "NYJ @ CLE", 0.65),
                       engine_against])
    # >=70%, engine backs it, ESPN not against, one line per player
    assert [p["player"] for p in out["picks"]] == ["A", "B", "C"]
    assert out["picks"][0]["p_win"] == 0.82
    assert set(out["safest_pair"]["legs"]) == {"A", "C"}             # A+B are teammates: not allowed
    assert abs(out["safest_pair"]["p_both"] - 0.82 * 0.76) < 1e-6



def test_most_likely_leaves_out_part_time_players(monkeypatch):
    from app.services import betting_service
    monkeypatch.setattr(betting_service, "_snap_share", {"part timer": 0.39, "starter": 0.85})

    def row(player, team):
        return {"player": player, "team": team, "game": f"{team} @ X", "market": "player_reception_yds",
                "market_label": "x", "odds_type": "goblin",
                "prizepicks": {"side": "More", "line": 9.5, "p_win": 0.85, "espn_agrees": None}}
    out = betting_service.most_likely([row("Part Timer", "DET"), row("Starter", "KC"), row("Rookie", "TEN")])
    assert [p["player"] for p in out["picks"]] == ["Starter", "Rookie"]  # unknown share passes

def test_pp_leg_rows_track_without_price():
    from app.services.betting_tracking import _row_values, profit
    v = _row_values(2026, 5, {"type": "pp_leg", "player": "A", "team": "KC", "game": "BUF @ KC", "home": "KC",
                              "away": "BUF", "kickoff": "2026-10-11T17:00:00Z", "market": "player_rush_yds",
                              "side": "More", "line": 30.5, "p_win": 0.8, "odds_type": "goblin"})
    assert v["side"] == "Over" and v["kind"] == "pp_leg" and not v["recommended"] and v["confidence"] == "likely"
    assert profit("won", v["units"], v["price"]) == 0.0


def test_zero_catch_games_for_low_volume_receivers():
    p_low, p_high = bm.zero_catch_prob(1.7), bm.zero_catch_prob(5.0)
    assert 0.20 < p_low < 0.35 and p_high < 0.05          # 2025: ~26-38% shut out at <2 projected catches
    assert bm.zero_catch_prob(None) is None
    y_old = bm.simulate_stat("player_reception_yds", 26.0, "zc")
    y_new = bm.simulate_stat("player_reception_yds", 26.0, "zc", p_zero=p_low)
    assert abs(y_new.mean() - y_old.mean()) / y_old.mean() < 0.05  # the mean is kept
    assert (y_new > 4.5).mean() < (y_old > 4.5).mean() - 0.10      # a 4.5-yard goblin is no longer ~90%
    r = bm.simulate_stat("player_receptions", 1.8, "zc", p_zero=p_low)
    assert abs((r == 0).mean() - p_low) < 0.03 and abs(r.mean() - 1.8) < 0.15
    assert (bm.simulate_stat("player_pass_yds", 240.0, "zc", p_zero=0.5) == 0).mean() < 0.01  # no zero-game mass for passing


def test_zero_rush_games():
    assert 0.40 < bm.zero_rush_prob(5.4) < 0.60 and bm.zero_rush_prob(60.0) < 0.05
    goff_old = (bm.simulate_stat("player_rush_yds", 5.4, "zr") > 0.5).mean()
    goff_new = (bm.simulate_stat("player_rush_yds", 5.4, "zr", p_zero=bm.zero_rush_prob(5.4)) > 0.5).mean()
    assert goff_old > 0.85 and goff_new < 0.65  # QBs projected 5-10 clear Over 0.5 ~61% of the time


def test_espn_must_confirm_the_edge_for_units():
    from app.services.betting_service import _espn_check
    bet = {"side": "Under", "line": 35.5, "market_prob": 0.50, "units": 2.5, "confidence": "high", "price": -109,
           "p_push": 0.0, "min_price": -124}
    lean = np.concatenate([np.full(505, 30.0), np.full(495, 40.0)])   # ESPN 50.5% Under: leans, no edge
    out = _espn_check(bet, lean, "player_rush_yds")
    assert out["espn_agrees"] and out["espn_confirms"] is False and out["units"] == 0.0
    strong = np.concatenate([np.full(700, 30.0), np.full(300, 40.0)])  # ESPN 70% Under: its own edge
    out = _espn_check(bet, strong, "player_rush_yds")
    assert out["espn_confirms"] and 0 < out["units"] <= 2.5


def test_prizepicks_value_needs_both_sources():
    from app.services.betting_service import pp_value, prizepicks_pairs
    assert pp_value(0.62, 0.50, 0.55, "player_receptions") == pytest.approx(bm.blend(0.50, 0.55))   # ESPN sets the value
    assert pp_value(0.62, 0.80, 0.55, "player_receptions") == 0.62                                 # ours is the smaller
    assert pp_value(0.62, 0.40, 0.55, "player_pass_yds") == 0.62                                   # passing: exempt
    assert pp_value(0.62, None, 0.55, "player_receptions") == 0.62

    def prop(player, team, p_win, p_value):
        return {"player": player, "team": team, "game": f"{team} game", "market": "player_receptions",
                "market_label": "Receptions", "projection": 3.0,
                "prizepicks": {"line": 2.5, "side": "Less", "p_win": p_win, "p_value": p_value, "p_push": 0.0,
                               "model_prob": p_win, "market_prob": 0.5, "book_line": 2.5, "espn_agrees": True}}
    out = prizepicks_pairs([prop("A", "KC", 0.62, 0.62), prop("B", "SF", 0.64, 0.49), prop("C", "DAL", 0.60, 0.58)])
    used = {l["player"] for pair in out["pairs"] for l in pair["legs"]}
    assert "B" not in used                       # its value chance (ESPN's) is under 50%
    pair = out["pairs"][0]
    assert pair["joint_prob"] == pytest.approx(0.62 * 0.58, abs=1e-4)
    assert {l["p_blend"] for l in pair["legs"]} == {0.62, 0.60}


def test_correlated_stacks_use_books_and_measured_correlation():
    from app.services.betting_service import correlated_stacks

    def row(player, team, game, market, side, q):
        return {"player": player, "team": team, "game": game, "market": market, "market_label": market,
                "odds_type": "standard", "prizepicks": {"side": side, "line": 10.5, "market_prob": q, "p_push": 0.0}}
    rows = [row("QB", "KC", "BUF @ KC", "player_pass_yds", "More", 0.52),
            row("WR", "KC", "BUF @ KC", "player_reception_yds", "More", 0.52),
            row("RB", "SF", "SF @ SEA", "player_rush_yds", "More", 0.56)]
    st = correlated_stacks(rows, payout=6.0)
    assert st, "QB + own WR in the same direction is a stack"
    s0 = st[0]
    assert {l["player"] for l in s0["legs"]} == {"QB", "WR", "RB"}
    assert s0["correlation"] == 0.38 and s0["p_all"] > s0["p_independent"] * 1.15
    assert abs(s0["ev"] - (s0["p_all"] * 6.0 - 1)) < 1e-3
    # Opposite directions on QB and his receiver pull apart: never a stack.
    assert all(not ({l["player"] for l in s["legs"]} >= {"QB", "WR"} and len({l["side"] for l in s["legs"][:2]}) == 2)
               for s in st)


def test_four_pick_stack_qb_and_two_receivers():
    from app.services.betting_service import correlated_stacks

    def row(player, team, game, market, side, q):
        return {"player": player, "team": team, "game": game, "market": market, "market_label": market,
                "odds_type": "standard", "prizepicks": {"side": side, "line": 10.5, "market_prob": q, "p_push": 0.0}}
    rows = [row("QB", "KC", "BUF @ KC", "player_pass_yds", "More", 0.52),
            row("WR1", "KC", "BUF @ KC", "player_reception_yds", "More", 0.52),
            row("WR2", "KC", "BUF @ KC", "player_receptions", "More", 0.52),
            row("RB", "SF", "SF @ SEA", "player_rush_yds", "More", 0.56)]
    four = [s for s in correlated_stacks(rows, payout=6.0, payout_4=10.0) if s["size"] == 4]
    assert four and {l["player"] for l in four[0]["legs"]} == {"QB", "WR1", "WR2", "RB"}
    assert four[0]["p_all"] > four[0]["p_independent"] * 1.2   # two positively correlated pairs
    assert len({l["team"] for l in four[0]["legs"]}) == 2        # PrizePicks: 2+ teams


def test_units_only_at_my_books(monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "BETTING_MY_BOOKS", "hardrockbet", raising=False)
    off_dk = _spread_game([("draftkings", -7.0, 130, -110), ("fanduel", -7.0, -110, -110), ("hardrockbet", -7.0, -110, -110)])
    spread = next(r for r in evaluate_game(off_dk) if r["market"] == "spread")
    assert spread["units"] == 0.0 and spread["book"] == "Hard Rock Bet"   # DraftKings' price isn't playable here
    off_hr = _spread_game([("draftkings", -7.0, -110, -110), ("fanduel", -7.0, -110, -110), ("hardrockbet", -7.0, 130, -110)])
    spread = next(r for r in evaluate_game(off_hr) if r["market"] == "spread")
    assert spread["units"] > 0 and spread["book"] == "Hard Rock Bet"


def test_passing_yards_are_a_symmetric_normal():
    s = bm.simulate_stat("player_pass_yds", 240.0, "py")
    assert abs(np.median(s) - 240) < 3 and abs(s.std() / 240 - bm.PASS_YDS_NORMAL_CV) < 0.01
    over_demon = float((s > 312.5).mean())     # 1.3x the projection
    assert 0.12 < over_demon < 0.18             # real: 14-18% on held-out seasons (the gamma said ~22%)


def test_price_ticket_rules_and_correlation():
    from app.services.betting_service import TicketError, price_ticket

    def leg(player, team, game, market, side, p):
        return {"player": player, "team": team, "game": game, "market": market, "side": side, "line": 10.5, "p_win": p}
    stack = [leg("QB", "KC", "G1", "player_pass_yds", "More", 0.52), leg("WR", "KC", "G1", "player_reception_yds", "More", 0.52),
             leg("RB", "SF", "G2", "player_rush_yds", "More", 0.55)]
    out = price_ticket(stack)
    assert out["p_all"] > out["p_independent"] * 1.15 and abs(sum(out["hits"]) - 1) < 1e-3
    assert out["breakeven_power"] == round(1 / out["p_all"], 2)
    for bad in (stack[:1], stack[:2], stack + [dict(stack[0])]):
        with pytest.raises(TicketError):
            price_ticket(bad)     # 1 pick; one team only; same player twice


def test_far_prizepicks_lines_follow_the_books_distribution():
    from app.services.betting_service import _prizepicks_leg
    # Books: 52.5 rushing yards is a coin flip; our projection says 77 (they disagree).
    fair = {52.5: 0.50}
    ours = bm.simulate_stat("player_rush_yds", 77.0, "far")
    leg = _prizepicks_leg(0.5, ours, fair, sides={"over"}, market="player_rush_yds")
    assert leg["market_prob"] > 0.95          # a lead back almost never finishes at 0 (was ~0.78 by additive shift)
    near = _prizepicks_leg(54.5, ours, fair, sides={"over"}, market="player_rush_yds")
    assert 0.42 < near["market_prob"] < 0.50  # near lines still shift a little from the books' 50%


def test_new_markets_group_and_alternate_lines_price_prizepicks():
    """2026-10-15: the Odds API's rush+rec key maps to ours, alternates go to
    "alt", and an Over-only alternate is de-vigged by the book's main hold."""
    from app.services.betting_service import _alt_fair_over, _group_offers, _pp_fair_over
    event = {"bookmakers": [
        {"key": "draftkings", "markets": [
            {"key": "player_rush_reception_yds", "outcomes": [
                {"name": "Over", "description": "A", "point": 70.5, "price": -110},
                {"name": "Under", "description": "A", "point": 70.5, "price": -110}]},
            {"key": "player_reception_yds", "outcomes": [
                {"name": "Over", "description": "B", "point": 50.5, "price": -110},
                {"name": "Under", "description": "B", "point": 50.5, "price": -110}]},
            {"key": "player_reception_yds_alternate", "outcomes": [
                {"name": "Over", "description": "B", "point": 29.5, "price": -400}]},
        ]},
        {"key": "prizepicks", "markets": [{"key": "player_reception_yds", "outcomes": [
            {"name": "Over", "description": "B", "point": 29.5, "price": 100}]}]},
    ]}
    g = _group_offers(event)
    assert ("A", "player_rush_rec_yds") in g
    b = g[("B", "player_reception_yds")]
    assert b["prizepicks"] == 29.5 and 29.5 in b["alt"]["draftkings"]
    alt = _alt_fair_over(b)
    assert math.isclose(alt[29.5], bm.implied_prob(-400) / (2 * bm.implied_prob(-110)), rel_tol=1e-6)
    fair = _pp_fair_over(b)
    assert math.isclose(fair[50.5], 0.5) and 29.5 in fair  # main line kept, alternate added


def test_poisson_center_for_interceptions():
    """An INT Over 0.5 at ~58% means a ~0.87 rate, not a 0.5 median."""
    from app.services.betting_service import _poisson_mean, market_center
    lam = _poisson_mean(0.5, 0.58)
    assert math.isclose(1 - math.exp(-lam), 0.58, rel_tol=1e-4)
    over, under = -150, 120
    offers = {"books": {"dk": {0.5: {"Over": over, "Under": under}}}}
    assert math.isclose(market_center("player_pass_interceptions", offers),
                        _poisson_mean(0.5, bm.devig_pair(over, under)[0]), rel_tol=1e-6)
    # Centering matches projections to the implied rate by ratio.
    pairs = [(0.6, 0.9, None)] * 10
    assert math.isclose(bm.fit_projection_scale("player_pass_interceptions", pairs), 1.5, rel_tol=1e-3)


def test_new_market_distributions_and_correlation_proxies():
    s = bm.simulate_stat("player_pass_rush_yds", 250, "t")
    assert abs(s.std() / 250 - bm.NORMAL_CV["player_pass_rush_yds"]) < 0.01
    s = bm.simulate_stat("player_rush_rec_yds", 80, "t")
    assert abs(s.std() / 80 - bm.GAMMA_CV["player_rush_rec_yds"]) < 0.02
    s = bm.simulate_stat("player_pass_interceptions", 0.8, "t")
    assert set(np.unique(s)) <= set(range(10)) and abs(s.mean() - 0.8) < 0.03
    # A QB's completions move with his receiver's yards; interceptions borrow nothing.
    assert bm.leg_correlation("player_pass_completions", "player_reception_yds", True, True) == 0.38
    assert bm.leg_correlation("player_pass_interceptions", "player_reception_yds", True, True) == 0.0


def test_interception_projection_compared_with_implied_rate():
    from app.services.betting_service import _outlier_center
    offers = {"books": {"dk": {0.5: {"Over": -135, "Under": 105}}}}
    center = _outlier_center("player_pass_interceptions", offers, 0.5)
    assert 0.7 < center < 0.85  # -135/+105 de-vigs to 54% over 0.5, a 0.78 rate
    assert not bm.projection_outlier("player_pass_interceptions", 0.9, market_line=center)
    assert bm.projection_outlier("player_pass_interceptions", 2.0, market_line=center)


def test_card_is_not_refilled_once_its_picks_kick_off():
    from app.services.betting_service import fill_card

    def rec(name, ev, **kw):
        return {"type": "player_prop", "player": name, "game": "G", "market": "player_rush_yds",
                "units": 0.0, "confidence": "none", "ev": ev, **kw}
    # Three fills already on record; their games have started, so they're off the board.
    staked = frozenset(("player_prop", n, "player_rush_yds") for n in ("A", "B", "C"))
    assert fill_card([rec("Leftover", 0.5)], staked) == 0
    # One still on the board keeps its spot; the two that started aren't replaced.
    recs = [rec("C", -0.02), rec("Leftover", 0.5)]
    assert fill_card(recs, staked) == 1 and recs[0]["card_fill"] and not recs[1].get("card_fill")
    # College picks don't count against the NFL card, and longshots never fill it.
    cfb = frozenset(("cfb_game", n, "spread") for n in ("A", "B", "C"))
    assert fill_card([rec("Long", 0.9, longshot=True), rec("Ok", 0.01)], cfb) == 1


def test_no_units_on_anytime_td_longshots(monkeypatch):
    from app.services import betting_service as bs

    monkeypatch.setattr(bs, "_is_mine", lambda book: True)
    offers = {"books": {"hardrockbet": {None: {"Yes": 4000}}}}
    monkeypatch.setattr(bs, "_td_yes_prices", lambda books: {"hardrockbet": 4000})
    for p_market, longshot in ((0.05, True), (0.20, False)):
        monkeypatch.setattr(bs, "_td_market_prob", lambda prices, scale: p_market)
        rec = bs.evaluate_player_prop("Some Player", "player_anytime_td", offers, 0.26, "seed", espn_projection=0.26)
        assert rec["longshot"] is longshot
        assert (rec["units"] == 0) is longshot
