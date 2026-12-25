"""Offline stand-ins for the ESPN and Polymarket feeds, in the response shapes verified
against the live APIs on 2026-12-24. Used by tests/test_soccer.py and `tests/fake_feeds.py demo`."""

import json
import math
import random
from datetime import date, datetime, timedelta, timezone

EPL = ["Arsenal", "Aston Villa", "AFC Bournemouth", "Brentford", "Brighton & Hove Albion", "Chelsea", "Crystal Palace", "Everton",
       "Fulham", "Leeds United", "Liverpool", "Manchester City", "Manchester United", "Newcastle United", "Nottingham Forest",
       "Sunderland", "Tottenham Hotspur", "West Ham United", "Wolverhampton Wanderers", "Burnley"]
PM_NAME = {"Brighton & Hove Albion": "Brighton & Hove Albion FC", "AFC Bournemouth": "AFC Bournemouth", "Wolverhampton Wanderers": "Wolverhampton Wanderers FC"}
ABBR = {"Arsenal": "ARS", "Aston Villa": "AVL", "AFC Bournemouth": "BOU", "Brentford": "BRE", "Brighton & Hove Albion": "BHA", "Chelsea": "CHE",
        "Crystal Palace": "CRY", "Everton": "EVE", "Fulham": "FUL", "Leeds United": "LEE", "Liverpool": "LIV", "Manchester City": "MNC",
        "Manchester United": "MAN", "Newcastle United": "NEW", "Nottingham Forest": "NFO", "Sunderland": "SUN", "Tottenham Hotspur": "TOT",
        "West Ham United": "WHU", "Wolverhampton Wanderers": "WOL", "Burnley": "BUR"}


def _pois(rng, lam):
    L, k, p = math.exp(-lam), 0, 1.0
    while True:
        p *= rng.random()
        if p <= L:
            return k
        k += 1


class World:
    def __init__(self, today, seed=7, upcoming_in=2):
        self.rng = random.Random(seed)
        self.today = today
        self.strength = {t: (self.rng.gauss(0, 0.25), self.rng.gauss(0, 0.2)) for t in EPL}
        self.squads = {t: [(f"{1000 * (i + 1) + j}", f"{t.split()[0]} Player{j}", "G" if j == 0 else ("CD-L" if j < 5 else ("AM" if j < 9 else "F")))
                           for j in range(16)] for i, t in enumerate(EPL)}
        self.matches = {}      # id -> dict
        self.by_day = {}
        self.finished_extra = set()
        d, rnd, gid = date(today.year if today.month >= 8 else today.year - 1, 8, 15), 0, 500000
        last = today + timedelta(days=upcoming_in)
        while d <= last:
            teams = EPL[:]
            self.rng.shuffle(teams)
            for i in range(0, 20, 2):
                gid += 1
                h, a = teams[i], teams[i + 1]
                m = {"id": str(gid), "home": h, "away": a, "date": datetime(d.year, d.month, d.day, 15 if i < 12 else 17, 30 if i >= 12 else 0, tzinfo=timezone.utc)}
                lh = 1.5 * math.exp(self.strength[h][0] + self.strength[a][1]) * 1.1
                la = 1.5 * math.exp(self.strength[a][0] + self.strength[h][1]) / 1.1
                m["lam"] = (lh, la)
                m["score"] = (_pois(self.rng, lh), _pois(self.rng, la))
                m["shots"] = (8 + _pois(self.rng, 5 * lh / 1.5), 7 + _pois(self.rng, 5 * la / 1.5))
                self.matches[m["id"]] = m
                self.by_day.setdefault(d, []).append(m)
            rnd += 1
            d += timedelta(days=7 if (last - d).days > 7 else max(1, (last - d).days))
        self.calls = {"espn_days": 0, "espn_summaries": 0, "pm": 0}

    def finished(self, m):
        return m["date"].date() < self.today or m["id"] in self.finished_extra

    # ---- ESPN -------------------------------------------------------------
    def _event(self, m):
        done = self.finished(m)
        comps = []
        for ha, t, i in (("home", m["home"], 0), ("away", m["away"], 1)):
            c = {"homeAway": ha, "score": str(m["score"][i] if done else 0), "winner": done and m["score"][i] > m["score"][1 - i],
                 "team": {"id": str(300 + EPL.index(t)), "abbreviation": ABBR[t], "displayName": t, "shortDisplayName": t.split()[0]},
                 "statistics": ([{"name": "totalShots", "displayValue": str(m["shots"][i])}, {"name": "shotsOnTarget", "displayValue": str(max(m["score"][i], m["shots"][i] // 3))},
                                 {"name": "wonCorners", "displayValue": "5"}, {"name": "possessionPct", "displayValue": "51.3" if i == 0 else "48.7"},
                                 {"name": "foulsCommitted", "displayValue": "11"}] if done else [])}
            comps.append(c)
        ev = {"id": m["id"], "date": m["date"].strftime("%Y-%m-%dT%H:%MZ"), "season": {"year": 2026, "type": 14308},
              "status": {"type": {"name": "STATUS_FULL_TIME" if done else "STATUS_SCHEDULED", "completed": done, "state": "post" if done else "pre"}},
              "competitions": [{"competitors": comps, "odds": [None] if done else [self._dk(m)]}]}
        return ev

    def _dk(self, m):
        from soccer_analyst.model import summarize, p_total_over
        S = summarize(*m["lam"])
        am = lambda p: str(round(-100 * p / (1 - p))) if p > 0.5 else "+" + str(round(100 * (1 - p) / p))
        v = 1.05
        return {"provider": {"name": "DraftKings"}, "overUnder": 2.5, "drawOdds": {"moneyLine": int(am(S["p_draw"] * v).replace("+", ""))},
                "moneyline": {"home": {"close": {"odds": am(S["p_home"] * v)}}, "away": {"close": {"odds": am(S["p_away"] * v)}}, "draw": {"close": {"odds": am(S["p_draw"] * v)}}},
                "total": {"over": {"close": {"line": "o2.5", "odds": am(p_total_over(S, 2.5) * v)}}, "under": {"close": {"line": "u2.5", "odds": am((1 - p_total_over(S, 2.5)) * v)}}},
                "pointSpread": {"home": {"close": {"line": "-0.5", "odds": "+105"}}, "away": {"close": {"line": "+0.5", "odds": "-125"}}}}

    def scoreboard(self, league, yyyymmdd):
        self.calls["espn_days"] += 1
        if league != "eng.1":
            return {"events": []}
        d = date(int(yyyymmdd[:4]), int(yyyymmdd[4:6]), int(yyyymmdd[6:]))
        return {"events": [self._event(m) for m in self.by_day.get(d, [])]}

    def summary(self, league, game_id):
        self.calls["espn_summaries"] += 1
        m = self.matches[str(game_id)]
        rng = random.Random(int(game_id))
        rosters = []
        for ha, t, i in (("home", m["home"], 0), ("away", m["away"], 1)):
            goals, shots = m["score"][i], m["shots"][i]
            sq = self.squads[t]
            starters, subs = sq[:11], sq[11:14]
            scorers = [rng.choice(starters[6:] + subs[:1]) for _ in range(goals)]
            shooters = [rng.choice(starters[5:] + subs) for _ in range(shots - goals)] + scorers
            roster = []
            for j, (pid, name, pos) in enumerate(sq):
                starter, sub_in, sub_out = j < 11, 11 <= j < 14, 8 <= j < 11
                g, sh = sum(1 for s in scorers if s[0] == pid), sum(1 for s in shooters if s[0] == pid)
                clock = f"{60 + 5 * (j % 3)}'"
                roster.append({"starter": starter, "subbedIn": sub_in, "subbedOut": sub_out, "position": {"abbreviation": pos if starter else "SUB"},
                               "athlete": {"id": pid, "displayName": name},
                               "stats": [{"name": "appearances", "value": 1 if (starter or sub_in) else 0}, {"name": "totalGoals", "value": g},
                                         {"name": "goalAssists", "value": 1 if (g == 0 and j == 9 and goals) else 0}, {"name": "totalShots", "value": sh},
                                         {"name": "shotsOnTarget", "value": max(g, sh // 2)}, {"name": "foulsCommitted", "value": 1},
                                         {"name": "yellowCards", "value": 0}, {"name": "redCards", "value": 0}, {"name": "saves", "value": 3 if j == 0 else 0}],
                               "plays": ([{"clock": {"displayValue": clock}, "substitution": True}] if (sub_in or sub_out) else [])})
            rosters.append({"homeAway": ha, "team": {"abbreviation": ABBR[t]}, "roster": roster})
        return {"rosters": rosters}

    # ---- Polymarket ---------------------------------------------------------
    def pm_events(self, series_id, offset=0):
        self.calls["pm"] += 1
        if str(series_id) != "10188" or offset:
            return []
        from soccer_analyst.model import summarize, p_total_over, p_btts, p_cover, p_team_over
        out = []
        mid_id = [9000000]

        def mk(q, group, mtype, p, liq, outcomes=("Yes", "No"), line=None, spread=0.01, skew=0.0):
            mid_id[0] += 1
            p = min(0.99, max(0.01, p + skew))
            d = {"id": mid_id[0], "question": q, "groupItemTitle": group, "sportsMarketType": mtype, "outcomes": json.dumps(list(outcomes)),
                 "outcomePrices": json.dumps([f"{p:.3f}", f"{1 - p:.3f}"]), "liquidity": str(liq), "spread": spread, "active": True, "closed": False}
            if line is not None:
                d["line"] = line
            return d

        for m in self.matches.values():
            if self.finished(m):
                continue
            h, a = PM_NAME.get(m["home"], m["home"] + " FC"), PM_NAME.get(m["away"], m["away"] + " FC")
            S = summarize(*m["lam"])
            ds = m["date"].strftime("%Y-%m-%d")
            base = f"epl-{h[:3].lower()}-{a[:3].lower()}-{ds}"
            st = m["date"].strftime("%Y-%m-%dT%H:%M:%SZ")
            skew = 0.07 if int(m["id"]) % 3 == 0 else 0.0          # the market disagrees with "truth" on a third of the matches
            common = {"startTime": st, "endDate": st, "eventDate": ds, "teams": [{"name": h, "abbreviation": h[:3].lower()}, {"name": a, "abbreviation": a[:3].lower()}]}
            out.append(dict(common, slug=base, title=f"{h} vs. {a}", markets=[
                mk(f"Will {h} win on {ds}?", h, "moneyline", S["p_home"], 160000, skew=-skew),
                mk(f"Will {h} vs. {a} end in a draw?", f"Draw ({h} vs. {a})", "moneyline", S["p_draw"], 180000),
                mk(f"Will {a} win on {ds}?", a, "moneyline", S["p_away"], 190000, skew=skew)]))
            more = [mk(f"{h} vs. {a}: O/U {l}", f"O/U {l}", "totals", p_total_over(S, l), 40000, ("Over", "Under"), l) for l in (0.5, 1.5, 2.5, 3.5, 4.5)]
            more += [mk(f"Spread: {h} (-1.5)", f"{h} (-1.5)", "spreads", p_cover(S, True, -1.5), 44000, (h, a), -1.5),
                     mk(f"Spread: {a} (-1.5)", f"{a} (-1.5)", "spreads", p_cover(S, False, -1.5), 42000, (a, h), -1.5),
                     mk(f"{h} vs. {a}: Both Teams to Score", "Both Teams to Score", "both_teams_to_score", p_btts(S), 31000),
                     mk(f"{h} vs. {a}: Both Teams to Score in First Half", "x", "both_teams_to_score_first_half", 0.2, 12000),
                     mk(f"{h} vs. {a}: {h} O/U 1.5", f"{h} O/U 1.5", "soccer_team_totals", p_team_over(S, True, 1.5), 24000, ("Over", "Under"), 1.5),
                     mk(f"{h} vs. {a}: {a} O/U 0.5", f"{a} O/U 0.5", "soccer_team_totals", p_team_over(S, False, 0.5), 15000, ("Over", "Under"), 0.5),
                     mk(f"{h} vs. {a}: 1st Half O/U 0.5", "1st Half O/U 0.5", "first_half_totals", 0.7, 14000, ("Over", "Under"), 0.5)]
            out.append(dict(common, slug=base + "-more-markets", title=f"{h} vs. {a} - More Markets", markets=more))
            star = self.squads[m["home"]][10][1]
            out.append(dict(common, slug=base + "-player-props", title=f"{h} vs. {a} - Player Props", markets=[
                mk(f"{star}: Anytime Goalscorer", f"Goalscorer: {star}", "soccer_anytime_goalscorer", 0.485, 11, spread=0.95),
                mk(f"{star}: 2+ goals", f"{star}: 2+ goals", "soccer_player_goals", 0.48, 2, line=1.5, spread=0.96)]))
            out.append(dict(common, slug=base + "-exact-score", title="x", markets=[mk("Exact Score: 1-0", "1-0", "soccer_exact_score", 0.1, 500)]))
        return out

    def get_json(self, url, params=None):
        params = params or {}
        if "/scoreboard" in url:
            return self.scoreboard(url.split("/soccer/")[1].split("/")[0], params["dates"])
        if "/summary" in url:
            return self.summary(url.split("/soccer/")[1].split("/")[0], params["event"])
        if url.endswith("/events"):
            return self.pm_events(params.get("series_id"), int(params.get("offset", 0)))
        raise ValueError(url)


def install(world):
    from soccer_analyst.ingest import espn, polymarket
    espn.get_json = world.get_json
    polymarket.get_json = world.get_json


if __name__ == "__main__":
    import sys
    sys.path.insert(0, ".")
    from soccer_analyst.ingest.espn import today_et
    from soccer_analyst import pipeline
    from soccer_analyst.__main__ import main
    import soccer_analyst.pipeline as P
    P.time.sleep = lambda s: None
    w = World(today_et())
    install(w)
    db = sys.argv[2] if len(sys.argv) > 2 else "data/soccer_demo.sqlite"
    main(["--db", db, "run", "--max-summaries", "400"])
    main(["--db", db, "export-site", sys.argv[3] if len(sys.argv) > 3 else "site_demo", "--embed"])
    print(w.calls)
