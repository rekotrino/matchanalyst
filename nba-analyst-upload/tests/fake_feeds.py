"""Offline stand-ins for the ESPN and Polymarket feeds, in the response shapes verified against
the live APIs (2026-12-24/25). Two ESPN competitions (one with line-ups and squads, one without)
plus a Polymarket-only competition. Used by tests/test_soccer.py and `python tests/fake_feeds.py demo`."""

import json
import math
import random
from datetime import datetime, timedelta, timezone

EPL = ["Arsenal", "Aston Villa", "AFC Bournemouth", "Brentford", "Brighton & Hove Albion", "Chelsea", "Crystal Palace", "Everton",
       "Fulham", "Leeds United", "Liverpool", "Manchester City", "Manchester United", "Newcastle United", "Nottingham Forest",
       "Sunderland", "Tottenham Hotspur", "West Ham United", "Wolverhampton Wanderers", "Burnley"]
AUS = ["Newcastle Jets", "Western Sydney Wanderers FC", "Sydney FC", "Melbourne City", "Melbourne Victory", "Adelaide United"]
PM_NAME = {"Brighton & Hove Albion": "Brighton & Hove Albion FC", "AFC Bournemouth": "AFC Bournemouth", "Wolverhampton Wanderers": "Wolverhampton Wanderers FC",
           "Newcastle Jets": "Newcastle United Jets FC", "Western Sydney Wanderers FC": "Western Sydney Wanderers FC", "Sydney FC": "Sydney FC",
           "Melbourne City": "Melbourne City FC", "Melbourne Victory": "Melbourne Victory FC", "Adelaide United": "Adelaide United FC"}
ABBR = {"Arsenal": "ARS", "Aston Villa": "AVL", "AFC Bournemouth": "BOU", "Brentford": "BRE", "Brighton & Hove Albion": "BHA", "Chelsea": "CHE",
        "Crystal Palace": "CRY", "Everton": "EVE", "Fulham": "FUL", "Leeds United": "LEE", "Liverpool": "LIV", "Manchester City": "MNC",
        "Manchester United": "MAN", "Newcastle United": "NEW", "Nottingham Forest": "NFO", "Sunderland": "SUN", "Tottenham Hotspur": "TOT",
        "West Ham United": "WHU", "Wolverhampton Wanderers": "WOL", "Burnley": "BUR",
        "Newcastle Jets": "NEW", "Western Sydney Wanderers FC": "WSW", "Sydney FC": "SYD", "Melbourne City": "MCY", "Melbourne Victory": "MVC", "Adelaide United": "ADE"}
LEAGUES = {"eng.1": ("700", "English Premier League", EPL), "aus.1": ("3906", "Australian A-League Men", AUS)}
TEAM_ID = {t: str(300 + i) for i, t in enumerate(EPL + AUS)}
TEAM_OF_ID = {v: k for k, v in TEAM_ID.items()}


def _pois(rng, lam):
    L, k, p = math.exp(-lam), 0, 1.0
    while True:
        p *= rng.random()
        if p <= L:
            return k
        k += 1


class World:
    def __init__(self, today, seed=7, upcoming_in=2, weeks=34):
        self.rng = random.Random(seed)
        self.today = today
        self.strength = {t: (self.rng.gauss(0, 0.25), self.rng.gauss(0, 0.2)) for t in EPL + AUS}
        self.squads = {t: [(f"{1000 * (i + 1) + j}", f"{t.split()[0]} Player{j}", "G" if j == 0 else ("CD-L" if j < 5 else ("AM" if j < 9 else "F")))
                           for j in range(16)] for i, t in enumerate(EPL + AUS)}
        self.matches, self.by_day, self.finished_extra = {}, {}, set()
        self.sold = {"Liverpool": self.squads["Liverpool"][10][0]}        # a striker who has left: not in the squad list any more
        self.injured = {"Arsenal": self.squads["Arsenal"][9][0]}
        gid = 500000
        last = today + timedelta(days=upcoming_in)
        d = last - timedelta(days=7 * weeks)
        while d <= last:
            for slug, (_, _, clubs) in LEAGUES.items():
                teams = clubs[:]
                self.rng.shuffle(teams)
                for i in range(0, len(teams), 2):
                    gid += 1
                    h, a = teams[i], teams[i + 1]
                    m = {"id": str(gid), "league": slug, "home": h, "away": a,
                         "date": datetime(d.year, d.month, d.day, 15 if i < 12 else 17, 30 if i >= 12 else 0, tzinfo=timezone.utc)}
                    lh = 1.5 * math.exp(self.strength[h][0] + self.strength[a][1]) * 1.1
                    la = 1.5 * math.exp(self.strength[a][0] + self.strength[h][1]) / 1.1
                    m["lam"] = (lh, la)
                    m["score"] = (_pois(self.rng, lh), _pois(self.rng, la))
                    m["shots"] = (8 + _pois(self.rng, 5 * lh / 1.5), 7 + _pois(self.rng, 5 * la / 1.5))
                    self.matches[m["id"]] = m
                    self.by_day.setdefault(d, []).append(m)
            d += timedelta(days=7)
        self.calls = {"days": 0, "summaries": 0, "rosters": 0, "pm_pages": 0}

    def finished(self, m):
        return m["date"].date() < self.today or m["id"] in self.finished_extra

    # ---- ESPN -------------------------------------------------------------
    def _event(self, m):
        done = self.finished(m)
        comps = []
        for ha, t, i in (("home", m["home"], 0), ("away", m["away"], 1)):
            comps.append({"homeAway": ha, "score": str(m["score"][i] if done else 0), "winner": done and m["score"][i] > m["score"][1 - i],
                          "team": {"id": TEAM_ID[t], "abbreviation": ABBR[t], "displayName": t, "shortDisplayName": t.split()[0]},
                          "statistics": ([{"name": "totalShots", "displayValue": str(m["shots"][i])},
                                          {"name": "shotsOnTarget", "displayValue": str(max(m["score"][i], m["shots"][i] // 3))},
                                          {"name": "wonCorners", "displayValue": "5"}, {"name": "possessionPct", "displayValue": "51.3" if i == 0 else "48.7"},
                                          {"name": "foulsCommitted", "displayValue": "11"}] if done else [])})
        return {"id": m["id"], "uid": f"s:600~l:{LEAGUES[m['league']][0]}~e:{m['id']}", "date": m["date"].strftime("%Y-%m-%dT%H:%MZ"),
                "season": {"year": 2026, "type": 14308, "slug": "regular-season"},
                "status": {"type": {"name": "STATUS_FULL_TIME" if done else "STATUS_SCHEDULED", "completed": done, "state": "post" if done else "pre"}},
                "competitions": [{"competitors": comps, "odds": [None] if done else [self._dk(m)]}]}

    def _dk(self, m):
        from soccer_analyst.model import p_total_over, summarize
        S = summarize(*m["lam"])
        am = lambda p: str(round(-100 * p / (1 - p))) if p > 0.5 else "+" + str(round(100 * (1 - p) / p))
        v = 1.05
        return {"provider": {"name": "DraftKings"}, "overUnder": 2.5, "drawOdds": {"moneyLine": int(am(S["p_draw"] * v).replace("+", ""))},
                "moneyline": {"home": {"close": {"odds": am(S["p_home"] * v)}}, "away": {"close": {"odds": am(S["p_away"] * v)}}, "draw": {"close": {"odds": am(S["p_draw"] * v)}}},
                "total": {"over": {"close": {"line": "o2.5", "odds": am(p_total_over(S, 2.5) * v)}}, "under": {"close": {"line": "u2.5", "odds": am((1 - p_total_over(S, 2.5)) * v)}}},
                "pointSpread": {"home": {"close": {"line": "-0.5", "odds": "+105"}}, "away": {"close": {"line": "+0.5", "odds": "-125"}}}}

    def scoreboard(self, yyyymmdd):
        self.calls["days"] += 1
        d = datetime(int(yyyymmdd[:4]), int(yyyymmdd[4:6]), int(yyyymmdd[6:])).date()
        return {"events": [self._event(m) for m in self.by_day.get(d, [])]}

    def summary(self, game_id):
        self.calls["summaries"] += 1
        m = self.matches[str(game_id)]
        if m["league"] != "eng.1":                      # small competitions: ESPN returns empty rosters
            return {"rosters": [{"homeAway": "home", "roster": []}, {"homeAway": "away", "roster": []}]}
        rng = random.Random(int(game_id))
        rosters = []
        for ha, t, i in (("home", m["home"], 0), ("away", m["away"], 1)):
            goals, shots = m["score"][i], m["shots"][i]
            sq = self.squads[t]
            starters, subs = sq[:11], sq[11:14]
            scorers = [rng.choice(starters[9:] + starters[6:] + subs[:1]) for _ in range(goals)]
            shooters = [rng.choice(starters[5:] + subs) for _ in range(shots - goals)] + scorers
            roster = []
            for j, (pid, name, pos) in enumerate(sq):
                starter, sub_in, sub_out = j < 11, 11 <= j < 14, 8 <= j < 11
                g, sh = sum(1 for s in scorers if s[0] == pid), sum(1 for s in shooters if s[0] == pid)
                roster.append({"starter": starter, "subbedIn": sub_in, "subbedOut": sub_out, "position": {"abbreviation": pos if starter else "SUB"},
                               "athlete": {"id": pid, "displayName": name},
                               "stats": [{"name": "appearances", "value": 1 if (starter or sub_in) else 0}, {"name": "totalGoals", "value": g},
                                         {"name": "goalAssists", "value": 1 if (g == 0 and j == 9 and goals) else 0}, {"name": "totalShots", "value": sh},
                                         {"name": "shotsOnTarget", "value": max(g, sh // 2)}, {"name": "foulsCommitted", "value": 1},
                                         {"name": "yellowCards", "value": 0}, {"name": "redCards", "value": 0}, {"name": "saves", "value": 3 if j == 0 else 0}],
                               "plays": ([{"clock": {"displayValue": f"{75 + 5 * (j % 3)}'"}, "substitution": True}] if (sub_in or sub_out) else [])})
            rosters.append({"homeAway": ha, "team": {"abbreviation": ABBR[t]}, "roster": roster})
        return {"rosters": rosters}

    def roster(self, league, team_id):
        self.calls["rosters"] += 1
        t = TEAM_OF_ID[str(team_id)]
        if league != "eng.1":
            raise RuntimeError("HTTP 404")
        out = []
        for pid, name, pos in self.squads[t]:
            if self.sold.get(t) == pid:
                continue
            inj = [{"status": "Out", "type": "hamstring"}] if self.injured.get(t) == pid else []
            out.append({"id": pid, "displayName": name, "position": {"abbreviation": pos}, "status": {"type": "active", "name": "Active"}, "injuries": inj})
        return {"athletes": out}

    # ---- Polymarket ---------------------------------------------------------
    def pm_events(self, params):
        self.calls["pm_pages"] += 1
        if int(params.get("offset", 0)) or str(params.get("tag_id")) != "100350":
            return []
        from soccer_analyst.model import p_btts, p_cover, p_team_over, p_total_over, summarize
        lo, hi = params.get("end_date_min"), params.get("end_date_max")
        out, mid = [], [9000000]

        def mk(q, group, mtype, p, liq, outcomes=("Yes", "No"), line=None, spread=0.01, skew=0.0):
            mid[0] += 1
            p = min(0.99, max(0.01, p + skew))
            d = {"id": mid[0], "question": q, "groupItemTitle": group, "sportsMarketType": mtype, "outcomes": json.dumps(list(outcomes)),
                 "outcomePrices": json.dumps([f"{p:.3f}", f"{1 - p:.3f}"]), "liquidity": str(liq), "spread": spread, "active": True, "closed": False}
            if line is not None:
                d["line"] = line
            return d

        for m in self.matches.values():
            st = m["date"].strftime("%Y-%m-%dT%H:%M:%SZ")
            if self.finished(m) or (lo and st < lo) or (hi and st > hi):
                continue
            h, a = PM_NAME.get(m["home"], m["home"] + " FC"), PM_NAME.get(m["away"], m["away"] + " FC")
            S = summarize(*m["lam"])
            ds = m["date"].strftime("%Y-%m-%d")
            code = "epl" if m["league"] == "eng.1" else "aus"
            base = f"{code}-{h[:3].lower()}-{a[:3].lower()}-{ds}"
            skew = 0.07 if int(m["id"]) % 3 == 0 else 0.0
            liq = 160000 if code == "epl" else 6000
            common = {"startTime": st, "endDate": st, "eventDate": ds, "teams": [{"name": h, "abbreviation": h[:3].lower()}, {"name": a, "abbreviation": a[:3].lower()}]}
            out.append(dict(common, slug=base, title=f"{h} vs. {a}", markets=[
                mk(f"Will {h} win on {ds}?", h, "moneyline", S["p_home"], liq, skew=-skew),
                mk(f"Will {h} vs. {a} end in a draw?", f"Draw ({h} vs. {a})", "moneyline", S["p_draw"], liq),
                mk(f"Will {a} win on {ds}?", a, "moneyline", S["p_away"], liq, skew=skew)]))
            more = [mk(f"{h} vs. {a}: O/U {l}", f"O/U {l}", "totals", p_total_over(S, l), liq / 4, ("Over", "Under"), l) for l in (0.5, 1.5, 2.5, 3.5, 4.5)]
            more += [mk(f"Spread: {h} (-1.5)", f"{h} (-1.5)", "spreads", p_cover(S, True, -1.5), liq / 4, (h, a), -1.5),
                     mk(f"Spread: {a} (-1.5)", f"{a} (-1.5)", "spreads", p_cover(S, False, -1.5), liq / 4, (a, h), -1.5),
                     mk(f"{h} vs. {a}: Both Teams to Score", "Both Teams to Score", "both_teams_to_score", p_btts(S), liq / 5),
                     mk(f"{h} vs. {a}: Both Teams to Score in First Half", "x", "both_teams_to_score_first_half", 0.2, 12000),
                     mk(f"{h} vs. {a}: {h} O/U 1.5", f"{h} O/U 1.5", "soccer_team_totals", p_team_over(S, True, 1.5), liq / 6, ("Over", "Under"), 1.5),
                     mk(f"{h} vs. {a}: {a} O/U 0.5", f"{a} O/U 0.5", "soccer_team_totals", p_team_over(S, False, 0.5), liq / 8, ("Over", "Under"), 0.5),
                     mk(f"{h} vs. {a}: 1st Half O/U 0.5", "1st Half O/U 0.5", "first_half_totals", 0.7, 14000, ("Over", "Under"), 0.5)]
            out.append(dict(common, slug=base + "-more-markets", title=f"{h} vs. {a} - More Markets", markets=more))
            star = self.squads[m["home"]][10][1]
            out.append(dict(common, slug=base + "-player-props", title=f"{h} vs. {a} - Player Props", markets=[
                mk(f"{star}: Anytime Goalscorer", f"Goalscorer: {star}", "soccer_anytime_goalscorer", 0.485, 11, spread=0.95),
                mk(f"{star}: 2+ goals", f"{star}: 2+ goals", "soccer_player_goals", 0.48, 2, line=1.5, spread=0.96)]))
            out.append(dict(common, slug=base + "-exact-score", title="x", markets=[mk("Exact Score: 1-0", "1-0", "soccer_exact_score", 0.1, 500)]))
        # a competition Polymarket lists but ESPN does not cover
        kick = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT15:00:00Z")
        if (not lo or kick >= lo) and (not hi or kick <= hi):
            out.append({"slug": f"idn1-per-bal-{kick[:10]}", "title": "Persebaya Surabaya vs. Bali United FC", "startTime": kick, "endDate": kick,
                        "teams": [{"name": "Persebaya Surabaya"}, {"name": "Bali United FC"}],
                        "markets": [mk("Will Persebaya Surabaya win?", "Persebaya Surabaya", "moneyline", 0.4, 4000)]})
        return out

    def get_json(self, url, params=None):
        params = params or {}
        if "leagues/dropdown" in url:
            return {"leagues": [{"id": v[0], "slug": k, "name": v[1]} for k, v in LEAGUES.items()]}
        if "/all/scoreboard" in url:
            return self.scoreboard(params["dates"])
        if "/all/summary" in url:
            return self.summary(params["event"])
        if "/roster" in url:
            parts = url.split("/soccer/")[1].split("/")
            return self.roster(parts[0], parts[2])
        if url.endswith("/events"):
            return self.pm_events(params)
        raise ValueError(url)


def install(world):
    from soccer_analyst.ingest import espn, polymarket
    espn.get_json = world.get_json
    polymarket.get_json = world.get_json


if __name__ == "__main__":
    import sys
    sys.path.insert(0, ".")
    import soccer_analyst.pipeline as P
    from soccer_analyst.__main__ import main
    from soccer_analyst.ingest.espn import today_et
    P.time.sleep = lambda s: None
    w = World(today_et())
    install(w)
    db = sys.argv[2] if len(sys.argv) > 2 else "data/soccer_demo.sqlite"
    for _ in range(3):
        main(["--db", db, "run", "--max-summaries", "400"])
    main(["--db", db, "export-site", sys.argv[3] if len(sys.argv) > 3 else "site_demo", "--embed"])
    print(w.calls)
