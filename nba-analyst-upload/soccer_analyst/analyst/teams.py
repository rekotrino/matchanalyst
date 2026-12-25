"""Team analytics: per-match lines, league norms, rolling profiles, and opponent-adjusted
attack / defence log-ratings (recency-weighted, shrunk toward average).

All competitions are rated in one pool, each club against the goal average of its own
domestic league, so European nights link the leagues together."""

import math
from collections import defaultdict
from datetime import date
from statistics import mean

from ..config import SETTINGS
from ..ingest.espn import FULL_TIME

METRICS = ["gf", "ga", "margin", "sf", "sa", "sotf", "sota", "corners", "corners_a", "poss"]


def build_lines(rows):
    lines = []
    for r in rows:
        if r.get("finish") != FULL_TIME:          # extra time / penalties: the 90-minute score is not what ESPN reports
            continue
        for home_side in (True, False):
            me, op = ("h", "a") if home_side else ("a", "h")
            gf, ga = (r["home_score"], r["away_score"]) if home_side else (r["away_score"], r["home_score"])
            lines.append({"game_id": r["game_id"], "league": r["league"], "date": r["date_et"], "team": r["home"] if home_side else r["away"],
                          "opp": r["away"] if home_side else r["home"], "is_home": int(home_side), "gf": gf, "ga": ga, "margin": gf - ga,
                          "sf": r.get(f"{me}_shots"), "sa": r.get(f"{op}_shots"), "sotf": r.get(f"{me}_sot"), "sota": r.get(f"{op}_sot"),
                          "corners": r.get(f"{me}_corners"), "corners_a": r.get(f"{op}_corners"), "poss": r.get(f"{me}_poss"),
                          "won": gf > ga, "drew": gf == ga})
    lines.sort(key=lambda x: (x["date"], x["game_id"]))
    return lines


def _avg(ls, m):
    v = [l[m] for l in ls if l.get(m) is not None]
    return mean(v) if v else None


def league_averages(lines):
    """{league: {...}} plus '_all'. home_factor = sqrt(home goals / away goals), shrunk toward the config value."""
    out = {}
    by = defaultdict(list)
    for l in lines:
        by[l["league"]].append(l)
        by["_all"].append(l)
    cfg = SETTINGS.model
    for lg, ls in by.items():
        a = {m: _avg(ls, m) for m in METRICS}
        a["n"] = len(ls) // 2
        hg, ag = _avg([l for l in ls if l["is_home"]], "gf"), _avg([l for l in ls if not l["is_home"]], "gf")
        n = a["n"]
        hf = math.sqrt(hg / ag) if hg and ag else cfg.home_factor
        a["home_factor"] = (hf * n + cfg.home_factor * 60) / (n + 60)
        a["gf"] = ((a["gf"] or cfg.league_gpg) * n + cfg.league_gpg * 30) / (n + 30)
        a["draw_rate"] = sum(1 for l in ls if l["drew"]) / len(ls) if ls else None
        out[lg] = a
    return out


def team_profile(lines, team):
    mine = [l for l in lines if l["team"] == team]
    prof = {"team": team, "games": len(mine)}
    for name, n in (("last5", 5), ("last10", 10), ("season", None)):
        w = mine[-n:] if n else mine
        b = {m: _avg(w, m) for m in METRICS}
        b["n"] = len(w)
        wins, draws = sum(1 for l in w if l["won"]), sum(1 for l in w if l["drew"])
        b["record"] = f"{wins}-{draws}-{len(w) - wins - draws}"
        b["btts"] = sum(1 for l in w if l["gf"] > 0 and l["ga"] > 0) / len(w) if w else None
        b["over25"] = sum(1 for l in w if l["gf"] + l["ga"] > 2.5) / len(w) if w else None
        b["clean_sheets"] = sum(1 for l in w if l["ga"] == 0)
        b["failed_to_score"] = sum(1 for l in w if l["gf"] == 0)
        prof[name] = b
    prof["home_net"] = _avg([l for l in mine if l["is_home"]], "margin")
    prof["away_net"] = _avg([l for l in mine if not l["is_home"]], "margin")
    prof["last_games"] = [{"date": l["date"], "opp": l["opp"], "home": l["is_home"], "pts": l["gf"], "opp_pts": l["ga"],
                           "margin": l["margin"], "finish": "", "league": l["league"]} for l in mine[-10:]]
    return prof


def strength_ratings(lines, lg, team_league, cfg=None):
    """att / def log-ratings (0 = average for the club's own league; def > 0 = concedes more)."""
    cfg = cfg or SETTINGS.model
    per_team = defaultdict(list)
    for l in lines:
        per_team[l["team"]].append(l)
    base = {t: (lg.get(team_league.get(t)) or lg.get("_all") or {}).get("gf") or cfg.league_gpg for t in per_team}
    hf = {t: (lg.get(team_league.get(t)) or lg.get("_all") or {}).get("home_factor") or cfg.home_factor for t in per_team}
    w = {}
    for t, ls in per_team.items():
        n = len(ls)
        for i, l in enumerate(ls):
            w[(t, l["game_id"])] = 0.5 ** ((n - 1 - i) / cfg.half_life)
    rating = {t: {"att": 0.0, "def": 0.0} for t in per_team}
    zero = {"att": 0.0, "def": 0.0}
    for _ in range(12):
        new = {}
        for t, ls in per_team.items():
            sw = gf = ga = xf = xa = 0.0
            for l in ls:
                ww = w[(t, l["game_id"])]
                h = hf[t] if l["is_home"] else 1 / hf[t]
                opp = rating.get(l["opp"], zero)
                sw += ww
                gf += ww * l["gf"]
                ga += ww * l["ga"]
                # what an average side of this league would score / concede against this opponent at this venue
                xf += ww * base[t] * h * math.exp(opp["def"])
                xa += ww * base.get(l["opp"], base[t]) / h * math.exp(opp["att"])
            k = cfg.shrink_games * base[t]           # pseudo-matches at league average pull thin samples toward 0
            new[t] = {"att": math.log((gf + k) / (xf + k)), "def": math.log((ga + k) / (xa + k)), "n": len(ls), "weight": sw}
        rating = new
    return rating


def rest_info(lines, team, game_date_et):
    mine = [l for l in lines if l["team"] == team and l["date"] < game_date_et]
    if not mine:
        return {"rest_days": None, "b2b": False, "games_last7": 0}
    gd = date.fromisoformat(game_date_et)
    dates = [date.fromisoformat(l["date"]) for l in mine]
    rest = (gd - max(dates)).days
    return {"rest_days": rest, "b2b": rest <= 3, "games_last7": sum(1 for d in dates if 0 < (gd - d).days <= 7)}


def flag_issues(prof, lg):
    w = prof["last10"]
    if not w["n"] or not lg:
        return [("note", 0, "No finished league matches in the window yet.")]
    out = []
    checks = [("gf", True, "Scoring freely ({v:+.2f} goals a match vs league)", "Short of goals ({v:+.2f} a match vs league)", 0.35),
              ("ga", False, "Tight at the back ({v:+.2f} conceded vs league)", "Leaking goals ({v:+.2f} conceded vs league)", 0.35),
              ("sf", True, "Creating shots ({v:+.1f} a match vs league)", "Few shots ({v:+.1f} a match vs league)", 2.0),
              ("sa", False, "Limiting shots ({v:+.1f} against vs league)", "Allowing shots ({v:+.1f} against vs league)", 2.0)]
    for m, good_pos, lab_good, lab_bad, thr in checks:
        if w.get(m) is None or lg.get(m) is None:
            continue
        v = w[m] - lg[m]
        if abs(v) >= thr:
            good = v > 0 if good_pos else v < 0
            out.append(("strength" if good else "issue", min(3, int(abs(v) / thr)), (lab_good if good else lab_bad).format(v=v)))
    if w.get("sf") and w.get("gf") is not None:
        conv = w["gf"] / w["sf"]
        if conv >= 0.15:
            out.append(("note", 0, f"Converting {100 * conv:.0f}% of shots over the last 10 - likely to cool off"))
        elif conv <= 0.07:
            out.append(("note", 0, f"Converting {100 * conv:.0f}% of shots over the last 10 - likely to pick up"))
    out.sort(key=lambda x: (-x[1], x[0]))
    return out
