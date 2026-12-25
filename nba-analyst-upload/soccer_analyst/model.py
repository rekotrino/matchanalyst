"""Score model for football: independent Poisson goals with the Dixon-Coles
low-score correction. Everything a market needs is read off one score matrix:
1X2, totals, both teams to score, handicaps and team totals (90 minutes).

The expected goals are anchored to the market (see ModelConfig.anchor_cap)."""

import math

from .config import SETTINGS

MAXG = 10


def _pois(lam, k):
    return math.exp(-lam) * lam ** k / math.factorial(k)


def score_matrix(lh, la, rho=None):
    rho = SETTINGS.model.dc_rho if rho is None else rho
    ph = [_pois(lh, k) for k in range(MAXG + 1)]
    pa = [_pois(la, k) for k in range(MAXG + 1)]
    M = [[ph[h] * pa[a] for a in range(MAXG + 1)] for h in range(MAXG + 1)]
    M[0][0] *= max(0.0, 1 - lh * la * rho)
    M[0][1] *= max(0.0, 1 + lh * rho)
    M[1][0] *= max(0.0, 1 + la * rho)
    M[1][1] *= max(0.0, 1 - rho)
    tot = sum(map(sum, M))
    return [[v / tot for v in row] for row in M]


def summarize(lh, la):
    M = score_matrix(lh, la)
    R = range(MAXG + 1)
    p_home = sum(M[h][a] for h in R for a in R if h > a)
    p_draw = sum(M[h][h] for h in R)
    return {"M": M, "exp_home": lh, "exp_away": la, "exp_total": lh + la, "p_home": p_home, "p_draw": p_draw,
            "p_away": max(0.0, 1 - p_home - p_draw)}


def p_total_over(S, line):
    M, R = S["M"], range(MAXG + 1)
    return sum(M[h][a] for h in R for a in R if h + a > line)


def p_btts(S):
    M, R = S["M"], range(1, MAXG + 1)
    return sum(M[h][a] for h in R for a in R)


def p_cover(S, home_side, line):
    """P(team's margin + line > 0). Half lines only on Polymarket; a whole line landing exactly is counted as not covered."""
    M, R = S["M"], range(MAXG + 1)
    return sum(M[h][a] for h in R for a in R if ((h - a) if home_side else (a - h)) + line > 0)


def p_team_over(S, home_side, line):
    M, R = S["M"], range(MAXG + 1)
    return sum(M[h][a] for h in R for a in R if (h if home_side else a) > line)


def expected_goals(home, away, ratings, lg_gpg, home_factor):
    rh = ratings.get(home) or {"att": 0.0, "def": 0.0}
    ra = ratings.get(away) or {"att": 0.0, "def": 0.0}
    lh = lg_gpg * math.exp(rh["att"] + ra["def"]) * home_factor
    la = lg_gpg * math.exp(ra["att"] + rh["def"]) / home_factor
    return min(4.5, max(0.2, lh)), min(4.5, max(0.2, la))


def american_to_prob(o):
    if o is None:
        return None
    return 100 / (o + 100) if o > 0 else -o / (-o + 100)


def devig(*ps):
    if any(p is None for p in ps):
        return None
    s = sum(ps)
    return [p / s for p in ps] if s > 0 else None


def total_from_over(line, p_over):
    """Expected total goals T such that P(Poisson(T) > line) = p_over."""
    lo, hi = 0.3, 7.0
    k = math.floor(line)
    for _ in range(50):
        t = (lo + hi) / 2
        p = 1 - sum(_pois(t, i) for i in range(k + 1))
        if p < p_over:
            lo = t
        else:
            hi = t
    return (lo + hi) / 2


def fit_to(target_sup, target_total):
    """Expected goals (home, away) whose score matrix has P(home) - P(away) = target_sup at the given total."""
    lo, hi = -3.0, 3.0
    lh = la = target_total / 2
    for _ in range(45):
        r = (lo + hi) / 2
        lh = target_total * math.exp(r) / (1 + math.exp(r))
        la = target_total - lh
        S = summarize(max(0.05, lh), max(0.05, la))
        if S["p_home"] - S["p_away"] < target_sup:
            lo = r
        else:
            hi = r
    return max(0.05, lh), max(0.05, la)


def anchor(lh, la, ref, games_played, cfg=None):
    """Blend the model with the market reference. ref: {p_home, p_draw, p_away, total} (any may be None).
    Returns (lh, la, model_weight)."""
    cfg = cfg or SETTINGS.model
    w = min(cfg.anchor_cap, games_played / (games_played + cfg.anchor_games)) if games_played > 0 else 0.0
    if not ref or (ref.get("p_home") is None and ref.get("total") is None):
        return lh, la, 1.0
    S = summarize(lh, la)
    sup_m = S["p_home"] - S["p_away"]
    sup = sup_m if ref.get("p_home") is None else w * sup_m + (1 - w) * (ref["p_home"] - ref["p_away"])
    tot = S["exp_total"] if ref.get("total") is None else w * S["exp_total"] + (1 - w) * ref["total"]
    lh2, la2 = fit_to(sup, tot)
    return lh2, la2, w
