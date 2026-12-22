"""betting_tracking: grading rules, profit and calibration (pure parts)."""
from types import SimpleNamespace

from app.services.betting_tracking import _record, calibration, game_outcome, profit, prop_outcome


def test_prop_outcomes():
    assert prop_outcome("player_reception_yds", "Over", 80.5, 189) == "won"
    assert prop_outcome("player_reception_yds", "Under", 80.5, 189) == "lost"
    assert prop_outcome("player_receptions", "Over", 5.0, 5) == "push"
    assert prop_outcome("player_anytime_td", "Yes", None, 1) == "won"
    assert prop_outcome("player_anytime_td", "Yes", None, 0) == "lost"


def test_game_outcomes():
    # CLE 27, PIT 24 (home CLE).
    assert game_outcome("spread", "CLE", -2.5, "CLE", 27, 24) == ("won", 3)
    assert game_outcome("spread", "CLE", -3.0, "CLE", 27, 24) == ("push", 3)
    assert game_outcome("spread", "PIT", 2.5, "CLE", 27, 24) == ("lost", -3)
    assert game_outcome("total", "Over", 47.5, "CLE", 27, 24) == ("won", 51)
    assert game_outcome("total", "Under", 47.5, "CLE", 27, 24) == ("lost", 51)


def test_profit_in_units():
    assert profit("won", 2.0, 150) == 3.0
    assert profit("won", 1.0, -110) == round(100 / 110, 3)
    assert profit("lost", 1.5, -110) == -1.5
    assert profit("push", 1.0, -110) == 0.0 and profit("void", 1.0, -110) == 0.0


def _pick(status, p_win, units=1.0, price=-110, model=None, market=None, kind="player_prop"):
    return SimpleNamespace(status=status, p_win=p_win, units=units, price=price, kind=kind,
                           model_prob=model, market_prob=market,
                           profit_units=profit(status, units, price))


def test_record_counts_units_and_roi():
    picks = [_pick("won", 0.6), _pick("lost", 0.6), _pick("won", 0.6, units=2.0), _pick("void", 0.6), _pick("pending", 0.6)]
    r = _record(picks)
    assert (r["won"], r["lost"], r["void"], r["pending"]) == (2, 1, 1, 1)
    assert r["units_staked"] == 4.0
    assert r["units_profit"] == round(3 * 100 / 110 - 1, 2)
    assert r["win_rate"] == round(2 / 3, 4)


def test_calibration_buckets_and_brier():
    picks = [_pick("won", 0.62, model=0.7, market=0.55), _pick("lost", 0.64, model=0.7, market=0.55),
             _pick("won", 0.31, model=0.3, market=0.3), _pick("push", 0.5)]
    c = calibration(picks)
    assert c["lines"] == 3  # push excluded
    assert {b["range"]: (b["n"], b["actual"]) for b in c["buckets"]} == {"30-40%": (1, 1.0), "60-70%": (2, 0.5)}
    assert c["brier"]["blend"] is not None and c["brier"]["model"] is not None


def test_college_finals_match_by_full_team_name():
    from app.services.betting_tracking import _completed_scores
    from app.services.espn_game_predictor import cfb_team_key

    def team(name, side, score):
        return {"homeAway": side, "score": str(score), "team": {"displayName": name, "abbreviation": name[:4]}}
    data = {"events": [
        {"competitions": [{"status": {"type": {"completed": True}},
                           "competitors": [team("UTEP Miners", "home", 17), team("Nevada Wolf Pack", "away", 31)]}]},
        {"competitions": [{"status": {"type": {"completed": False}},
                           "competitors": [team("Memphis Tigers", "home", 7), team("UAB Blazers", "away", 3)]}]},
    ]}
    finals = _completed_scores(data, lambda t: cfb_team_key(t.get("displayName")))
    # The Odds API's spelling of the same teams finds the final; unfinished games are left out.
    assert finals[(cfb_team_key("UTEP Miners"), cfb_team_key("Nevada Wolf Pack"))] == (17.0, 31.0)
    assert len(finals) == 1
    # College spreads grade with full team names as the side (Nevada -8.5 won by 14).
    outcome, actual = game_outcome("spread", "Nevada Wolf Pack", -8.5, "UTEP Miners", 17, 31)
    assert outcome == "won" and actual == 14


def test_results_filter_by_sport(monkeypatch):
    """summarize(sport=...) only counts that sport's pick kinds."""
    from app.services import betting_tracking as bt

    class FakeQuery:
        def __init__(self, picks):
            self.picks = picks
        def filter(self, cond):
            # Only the kind filter is used in this test; read its allowed values.
            kinds = set(cond.right.value) if hasattr(cond.right, "value") else None
            return FakeQuery([p for p in self.picks if kinds is None or p.kind in kinds])
        def all(self):
            return self.picks

    def pick(kind, status, units=1.0):
        return SimpleNamespace(kind=kind, status=status, units=units, recommended=True, price=100,
                               profit_units=units if status == "won" else -units, p_win=0.55, model_prob=0.6,
                               market_prob=0.5, season=2026, week=6, confidence="lean", market="spread",
                               id=1, subject="x", game="A @ B", side="A", line=1.5, book="FanDuel", ev=0.05,
                               projection=None, kickoff=None, actual=None, engine_version=None)
    picks = [pick("game", "won"), pick("player_prop", "lost"), pick("cfb_game", "won"), pick("cfb_game", "won")]

    class FakeSession:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def query(self, _): return FakeQuery(picks)

    monkeypatch.setattr(bt, "SessionLocal", FakeSession)
    assert bt.summarize(sport="nfl")["overall"]["bets"] == 2
    assert bt.summarize(sport="cfb")["overall"]["won"] == 2
    every = bt.summarize()
    assert every["overall"]["bets"] == 4 and set(every["by_sport"]) == {"NFL", "College"}


def test_live_picks_flag_model_only_bets(monkeypatch):
    """Picks for a game under way stay listed; an old-engine bet whose price
    was worse than the books' fair chance is marked model_only, a fill isn't."""
    from datetime import datetime, timezone
    from app.services import betting_tracking as bt

    kickoff = datetime(2026, 11, 10, 1, 15, tzinfo=timezone.utc)

    def pick(kind, market, side, price, market_prob, confidence):
        return SimpleNamespace(kind=kind, subject="Ben Yurosek" if kind == "player_prop" else "BUF @ MIN",
                               game="BUF @ MIN", market=market, side=side, line=0.5, book="Hard Rock Bet",
                               price=price, units=3.0 if confidence != "fill" else 0.5, confidence=confidence,
                               p_win=0.6, p_push=0.0, market_prob=market_prob, ev=0.05, kickoff=kickoff,
                               engine_version="2026-10-15.1")
    rows = [pick("player_prop", "player_receptions", "Under", 100, 0.459, "high"),
            pick("player_prop", "player_receptions", "Under", 120, 0.50, "high"),
            pick("game", "spread", "MIN", -115, 0.544, "fill")]

    class FakeQuery:
        def filter(self, *a): return self
        def order_by(self, *a): return self
        def all(self): return rows

    class FakeSession:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def query(self, _): return FakeQuery()

    monkeypatch.setattr(bt, "SessionLocal", FakeSession)
    live = bt.live_picks(datetime(2026, 11, 10, 2, 0, tzinfo=timezone.utc))
    assert [p["model_only"] for p in live] == [True, False, False]
    assert live[2]["card_fill"] and live[0]["player"] == "Ben Yurosek" and live[2]["player"] is None


def test_misfiled_rows_do_not_count_against_the_card(monkeypatch):
    from contextlib import nullcontext
    from datetime import datetime, timezone
    from unittest.mock import MagicMock

    from app.services import betting_tracking as bt

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [
        ("game", "SEA @ PHI", "spread", datetime(2026, 12, 20, 18, tzinfo=timezone.utc)),   # week 15's game
        ("game", "HOU @ PHI", "spread", datetime(2026, 12, 25, 1, tzinfo=timezone.utc)),    # week 16's
    ]
    monkeypatch.setattr(bt, "SessionLocal", lambda: nullcontext(db))
    assert bt.staked_keys(2026, 16) == {("game", "HOU @ PHI", "spread")}
