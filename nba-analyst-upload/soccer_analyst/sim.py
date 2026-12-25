"""Match simulation from recent form and the current squad.

For each side: attack and defence from its last 10 matches (the last 5 count double), adjusted for
the strength of the opponents faced; attack scaled down for the share of recent goal involvement
(goals + assists) belonging to players who are no longer in the squad or are listed injured.
The match is then played 10,000 times from the resulting score distribution.

This is deliberately NOT anchored to the market, so it can be compared with the market price and
with the board's working numbers. On its own it is a weaker forecast than a liquid market."""

import math

import numpy as np

from .config import SETTINGS
from .model import MAXG, score_matrix

ZERO = {"att": 0.0, "def": 0.0}


def form_rating(team_lines, ratings, base, hf, cfg=None):
    """Opponent-adjusted attack / defence log-ratings from the side's last `form_games` matches."""
    cfg = cfg or SETTINGS.sim
    ls = team_lines[-cfg.form_games:]
    gf = ga = xf = xa = 0.0
    for i, l in enumerate(ls):
        w = 2.0 if i >= len(ls) - cfg.recent_games else 1.0
        h = hf if l["is_home"] else 1 / hf
        opp = ratings.get(l["opp"]) or ZERO
        gf += w * l["gf"]
        ga += w * l["ga"]
        xf += w * base * h * math.exp(opp["def"])
        xa += w * base / h * math.exp(opp["att"])
    k = cfg.form_shrink * base
    return {"att": math.log((gf + k) / (xf + k)), "def": math.log((ga + k) / (xa + k)), "n": len(ls),
            "gf": sum(l["gf"] for l in ls), "ga": sum(l["ga"] for l in ls),
            "record": [("W" if l["won"] else "D" if l["drew"] else "L") for l in ls]}


def squad_view(team_game_ids, player_games, roster, cfg=None):
    """Who carries the side's goals and who is missing.

    team_game_ids: the side's last matches (ids). player_games: [games] per player for this team.
    roster: {player_id: {available, note}} or None when ESPN has no squad list for the club.
    -> {factor, missing[], weights{player_id: (name, weight)}, known}"""
    cfg = cfg or SETTINGS.sim
    ids = set(team_game_ids)
    n_team = max(1, len(ids))
    rows = []
    for games in player_games:
        g = [x for x in games if x["game_id"] in ids]
        if not g:
            continue
        mins = sum(x.get("min") or 0 for x in g)
        last5 = set(team_game_ids[-5:])
        rows.append({"player_id": g[-1]["player_id"], "player": g[-1]["player"], "position": g[-1].get("position"), "min": mins,
                     "apps": len(g), "inv": sum((x.get("g") or 0) + (x.get("a") or 0) for x in g),
                     "threat": sum((x.get("g") or 0) + 0.3 * (x.get("sot") or 0) + 0.1 * (x.get("sh") or 0) for x in g),
                     "recent_share": sum(x.get("min") or 0 for x in g if x["game_id"] in last5) / (90.0 * max(1, len(last5)))})
    if not rows:
        return {"factor": 1.0, "missing": [], "weights": {}, "known": False, "lineups": False}
    known = bool(roster)
    team_inv = sum(r["inv"] for r in rows)
    missing = []
    for r in rows:
        ro = roster.get(r["player_id"]) if known else None
        r["out"] = known and (ro is None or not ro.get("available"))
        if r["out"] and r["min"] >= 180:
            missing.append({"player": r["player"], "note": (ro or {}).get("note") or "not in the current squad list",
                            "share": (r["inv"] / team_inv) if team_inv else 0.0, "min": r["min"]})
    miss_share = sum(m["share"] for m in missing) if team_inv >= 4 else 0.0
    factor = max(1 - cfg.max_squad_cut, 1 - cfg.missing_weight * miss_share)
    weights = {}
    for r in rows:
        if r["out"] or r["position"] == "G" or not r["min"]:
            continue
        # threat per minute on the pitch x share of recent minutes played
        weights[r["player_id"]] = (r["player"], (r["threat"] + 0.05) / r["min"] * 90.0 * min(1.0, r["recent_share"]))
    missing.sort(key=lambda m: -m["share"])
    return {"factor": factor, "missing": missing[:6], "weights": weights, "known": known, "lineups": True}


def simulate(game_id, lh, la, squads, cfg=None):
    """Play the match cfg.runs times. squads: {'home': squad_view, 'away': squad_view} (weights may be empty)."""
    cfg = cfg or SETTINGS.sim
    M = np.array(score_matrix(lh, la), dtype=float).ravel()
    M /= M.sum()
    rng = np.random.default_rng(int(game_id) % (2 ** 32) if str(game_id).isdigit() else abs(hash(game_id)) % (2 ** 32))
    idx = rng.choice(M.size, size=cfg.runs, p=M)
    h, a = idx // (MAXG + 1), idx % (MAXG + 1)
    n = float(cfg.runs)
    tot = h + a
    scores, counts = np.unique(idx, return_counts=True)
    order = np.argsort(-counts)[:6]
    out = {"runs": cfg.runs, "exp_home": float(h.mean()), "exp_away": float(a.mean()),
           "p_home": float((h > a).sum() / n), "p_draw": float((h == a).sum() / n), "p_away": float((h < a).sum() / n),
           "over15": float((tot > 1.5).sum() / n), "over25": float((tot > 2.5).sum() / n), "over35": float((tot > 3.5).sum() / n),
           "btts": float(((h > 0) & (a > 0)).sum() / n), "home_clean_sheet": float((a == 0).sum() / n),
           "away_clean_sheet": float((h == 0).sum() / n),
           "scores": [[int(scores[i] // (MAXG + 1)), int(scores[i] % (MAXG + 1)), float(counts[i] / n)] for i in order],
           "scorers": {}}
    for side, goals in (("home", h), ("away", a)):
        w = (squads.get(side) or {}).get("weights") or {}
        tw = sum(v[1] for v in w.values())
        rows = []
        if tw > 0:
            for pid, (name, wt) in w.items():
                share = 0.92 * wt / tw                      # ~8% of goals go to players outside this list or are own goals
                rows.append({"player_id": pid, "player": name, "p_score": float((1 - (1 - share) ** goals).mean()), "share": share})
            rows.sort(key=lambda r: -r["p_score"])
        out["scorers"][side] = rows[:6]
    return out
