"""Is "rush attempts Under" an edge? Test it on real 2025 lines.

2026 weeks 5-15 had Unders beating the books' fair chance by 7-8 points.
This fetches the one market the 2025 run didn't (historical: 10 credits a
game, cached) and grades every line at the same snapshot as
backtest_props.py. From backend/:

    python scripts/experiments/props_hist_rush_att.py fetch --max-credits 2800
    python scripts/experiments/props_hist_rush_att.py run      # free

Uses the event lists backtest_props.py cached; the request URL carries the
key, so it is never printed.
"""
import argparse
import json
import os
import sys
from datetime import datetime

import numpy as np

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(HERE, "..", ".."))
import backtest_props as bp  # noqa: E402
from app.services import betting_model as bm  # noqa: E402

SEASON = 2025
MARKET = "player_rush_attempts"


def _path(game_id: str) -> str:
    return os.path.join(bp.HIST, f"ratt_{game_id}.json")


def fetch(max_games: int, max_credits: int):
    budget, done = bp.Budget(max_credits), 0
    for week in range(1, 19):
        with open(os.path.join(bp.HIST, f"events_{SEASON}_{week}.json")) as f:
            by_teams = {(e["home_team"], e["away_team"]): e for e in json.load(f).get("data") or []}
        for r in bp.week_rows(SEASON, week):
            path = _path(r["game_id"])
            ev = by_teams.get(tuple(bp.FULL_NAME[bp.odds_service.normalize_team(r[s])]
                                    for s in ("home_team", "away_team")))
            if os.path.exists(path) or not ev:
                continue
            if done >= max_games or not budget.allows(bp.COST_PER_MARKET):
                print(f"Stopped: {done} games, spent {budget.spent}, account {budget.remaining}")
                return
            data = bp._hist_get(f"/events/{ev['id']}/odds", {
                "date": bp._iso(bp._kickoff_utc(r) - bp.SNAPSHOT_LEAD),
                "bookmakers": ",".join(bp.odds_service.PROP_BOOKMAKERS),
                "markets": MARKET, "oddsFormat": "american"}, budget)
            if not data or "data" not in data:
                continue
            with open(path, "w") as f:
                json.dump({**data, "game_id": r["game_id"], "week": week}, f)
            done += 1
    print(f"Done: {done} games, spent {budget.spent}, account {budget.remaining}")


def lines():
    """One row per player line at the books' main number."""
    weekly, out = {}, []
    for name in sorted(os.listdir(bp.HIST)):
        if not name.startswith("ratt_"):
            continue
        with open(os.path.join(bp.HIST, name)) as f:
            d = json.load(f)
        week, event = d["week"], d["data"]
        if week not in weekly:
            weekly[week] = (bp._index(bp._get("projections", SEASON, week)), bp._index(bp._get("stats", SEASON, week)))
        projections, actual = weekly[week]
        teams = (bp.bs._team(event.get("home_team")), bp.bs._team(event.get("away_team")))
        for (player, market), offers in bp.bs._group_offers(event).items():
            key = bp.normalize_name(player)
            team = next((t for t in teams if projections.get((key, t)) is not None), None)
            st = actual.get((key, team))
            fair = bp.bs._fair_over(offers["books"])
            if market != MARKET or not fair or not st or not st.get("gp"):
                continue
            line = min(fair, key=lambda pt: abs(fair[pt] - 0.5))
            value = float(st.get("rush_att") or 0.0)
            if value == line:
                continue
            unders = {b: pts[line]["Under"] for b, pts in offers["books"].items()
                      if line in pts and "Under" in pts[line]}
            out.append({"week": week, "game": d["game_id"], "line": line, "under": value < line,
                        "fair_under": 1 - fair[line], "hard_rock": unders.get("hardrockbet"),
                        "best": max(unders.values(), key=bm.american_to_decimal) if unders else None})
    return out


def run():
    rows = lines()
    rng = np.random.default_rng(7)

    def ci(sel, value):
        games = {}
        for r in sel:
            games.setdefault(r["game"], []).append(value(r))
        totals = np.array([(sum(v), len(v)) for v in games.values()])
        picks = rng.integers(0, len(totals), (3000, len(totals)))
        boot = totals[picks, 0].sum(1) / totals[picks, 1].sum(1)
        mean = totals[:, 0].sum() / totals[:, 1].sum()
        return f"{mean:+.1%} [{np.percentile(boot, 2.5):+.1%}, {np.percentile(boot, 97.5):+.1%}]"

    def pnl(r, book):
        return bm.american_to_decimal(r[book]) - 1 if r["under"] else -1.0

    for label, sel in (("all weeks", rows), ("weeks 1-9", [r for r in rows if r["week"] <= 9]),
                       ("weeks 10-18", [r for r in rows if r["week"] > 9]),
                       ("line under 13.5", [r for r in rows if r["line"] < 13.5]),
                       ("line 13.5+", [r for r in rows if r["line"] >= 13.5])):
        if not sel:
            continue
        print(f"{label}: n={len(sel)}, Under {np.mean([r['under'] for r in sel]):.1%} "
              f"(books said {np.mean([r['fair_under'] for r in sel]):.1%}); "
              f"minus fair {ci(sel, lambda r: r['under'] - r['fair_under'])}")
        for book in ("hard_rock", "best"):
            priced = [r for r in sel if r[book] is not None]
            if priced:
                print(f"    flat Under at {book}: n={len(priced)} ROI {ci(priced, lambda r: pnl(r, book))}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("fetch", "run"))
    ap.add_argument("--max-games", type=int, default=999)
    ap.add_argument("--max-credits", type=int, default=0)
    a = ap.parse_args()
    fetch(a.max_games, a.max_credits) if a.cmd == "fetch" else run()
