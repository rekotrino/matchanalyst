"""Player analytics: minutes, per-90 rates and Poisson projections for goals, assists,
shots and shots on target. Probabilities are blended lightly with the player's real
hit rate on the line, as in the other engines."""

import math
from collections import Counter, defaultdict
from statistics import mean, pstdev

STATS = ("g", "a", "sh", "sot")
STAT_LABEL = {"g": "Goals", "a": "Assists", "sh": "Shots", "sot": "Shots on target", "min": "Minutes"}
HALF_LIFE = 10.0
SHRINK = 8.0


def _w(n, i):
    return 0.5 ** ((n - 1 - i) / HALF_LIFE)


def player_games(rows):
    """{player_id: [games played, oldest first]} with the position filled from the player's usual one."""
    by = defaultdict(list)
    for r in rows:
        if (r.get("min") or 0) > 0:
            by[r["player_id"]].append(dict(r))
    for games in by.values():
        pos = Counter(g["position"] for g in games if g.get("position")).most_common(1)
        for g in games:
            g["position"] = pos[0][0] if pos else None
    return by


def profile(games):
    g = games[-1]
    out = {"player_id": g["player_id"], "player": g["player"], "team": g["team"], "position": g.get("position"),
           "games": len(games), "last_date": g["date_et"], "starter_rate": mean(x.get("starter") or 0 for x in games[-10:])}
    for name, n in (("last5", 5), ("last10", 10), ("season", None)):
        win = games[-n:] if n else games
        b = {"n": len(win)}
        for s in ("min",) + STATS:
            vals = [x.get(s) or 0 for x in win]
            b[s] = mean(vals)
            b[s + "_sd"] = pstdev(vals) if len(vals) > 1 else None
        mins = sum(x.get("min") or 0 for x in win)
        for s in STATS:
            b[s + "_90"] = 90 * sum(x.get(s) or 0 for x in win) / mins if mins else 0
        out[name] = b
    out["trend"] = {k: out["last5"][k] - out["last10"][k] for k in ("min",) + STATS}
    out["recent"] = [{"date": x["date_et"], "opp": x["away"] if x["team"] == x["home"] else x["home"], "home": x["team"] == x["home"],
                      "min": x.get("min"), "g": x.get("g"), "a": x.get("a"), "sh": x.get("sh"), "sot": x.get("sot"),
                      "starter": x.get("starter")} for x in games[-10:]]
    return out


def hit_rate(games, stat, line, n=10):
    win = games[-n:] if n else games
    if not win:
        return None, 0
    vals = [x.get(stat) or 0 for x in win]
    return sum(1 for v in vals if v > line) / len(vals), len(vals)


def projection(games, stat, factor=1.0):
    n = len(games)
    if not n:
        return None
    ws = [_w(n, i) for i in range(n)]
    mins = [x.get("min") or 0 for x in games]
    vals = [x.get(stat) or 0 for x in games]
    rate_recent = sum(w * v for w, v in zip(ws, vals)) / max(1e-6, sum(w * m for w, m in zip(ws, mins)))
    rate_season = sum(vals) / max(1e-6, sum(mins))
    eff = sum(ws)
    rate = (rate_recent * eff + rate_season * SHRINK) / (eff + SHRINK)
    min_recent = sum(w * m for w, m in zip(ws, mins)) / eff
    min_proj = (min_recent * eff + mean(mins) * SHRINK) / (eff + SHRINK)
    lam = max(0.0, rate * min_proj * factor)
    return {"mean": lam, "sd": math.sqrt(lam) if lam > 0 else 0.0, "minutes": min_proj, "rate90": rate * 90, "n": n}


def _cdf(lam, k):
    if k < 0:
        return 0.0
    s, term = 0.0, math.exp(-lam)
    for i in range(int(k) + 1):
        s += term
        term *= lam / (i + 1)
    return min(1.0, s)


def p_over(proj, line):
    return 1.0 - _cdf(proj["mean"], math.floor(line))


def blended_p_over(games, stat, line, proj):
    pm = p_over(proj, line)
    hr, hn = hit_rate(games, stat, line, 10)
    w = 0.8 if hn >= 8 else (0.9 if hn >= 5 else 1.0)
    return (w * pm + (1 - w) * hr) if hr is not None else pm


def team_rotation(by_player, team, top_n=16, min_games=1):
    rows = []
    for games in by_player.values():
        if games[-1]["team"] != team:
            continue
        g = [x for x in games if x["team"] == team]
        if len(g) >= min_games:
            rows.append(profile(g))
    rows.sort(key=lambda p: (p["games"] < 3, -p["last5"]["min"]))
    return rows[:top_n]
