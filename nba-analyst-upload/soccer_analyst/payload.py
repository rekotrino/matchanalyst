"""Dashboard payload for the football board (read-only). Uses the generic shape the shared
dashboard page understands: stat names and table columns travel in the payload."""

import json
from datetime import datetime

from .analyst import players as pl
from .config import SETTINGS, SHORT_LABELS, TOP_LEAGUES
from .ingest.espn import ET
from .model import p_btts, p_cover, p_total_over
from .pipeline import analyze_game, backfill_left, build_context, league_label, performance, team_rotation, upcoming
from .scanner import select_daily
from .storage import Store

TOP_SET = set(TOP_LEAGUES)
STAT_NAMES = {"g": "Goals", "a": "Assists", "sh": "Shots", "sot": "Shots on target", "min": "Minutes"}


def _num(v, nd=3):
    return round(v, nd) if isinstance(v, float) else v


def _clean(o, nd=3):
    """Round floats and drop nulls (the page treats a missing field like a null one)."""
    if isinstance(o, float):
        return round(o, nd)
    if isinstance(o, dict):
        return {k: _clean(v, nd) for k, v in o.items() if v is not None}
    if isinstance(o, (list, tuple)):
        return [_clean(v, nd) for v in o]
    return o


def _rotation_entry(p):
    return {"player_id": p["player_id"], "player": p["player"], "team": p["team"], "position": p["position"], "games": p["games"],
            "starter_rate": _num(p["starter_rate"], 2), "last5": _clean(p["last5"], 2), "last10": _clean(p["last10"], 2),
            "season": _clean(p["season"], 2), "trend": _clean(p["trend"], 2), "recent": p["recent"]}


def _profile(p):
    l10, l5 = p["last10"], p["last5"]
    summary = []
    f = lambda v, nd=2: "–" if v is None else f"{v:.{nd}f}"
    if l10["n"]:
        summary.append(["Last 10", f"{l10['record']} (W-D-L) · scored {f(l10['gf'])} · conceded {f(l10['ga'])} · shots {f(l10['sf'], 1)} for / {f(l10['sa'], 1)} against"
                                   f" · on target {f(l10['sotf'], 1)} / {f(l10['sota'], 1)} · corners {f(l10['corners'], 1)} · possession {f(l10['poss'], 0)}%"])
        summary.append(["Goals markets", f"over 2.5 in {100 * (l10['over25'] or 0):.0f}% · both teams scored in {100 * (l10['btts'] or 0):.0f}% · "
                                         f"{l10['clean_sheets']} clean sheets · failed to score {l10['failed_to_score']} times"])
        summary.append(["Last 5", f"{l5['record']} · scored {f(l5['gf'])} · conceded {f(l5['ga'])}"])
    if p["home_net"] is not None and p["away_net"] is not None:
        summary.append(["Splits", f"home goal difference {p['home_net']:+.2f} a match · away {p['away_net']:+.2f}"])
    return {"team": p["team"], "games": p["games"], "summary": summary, "last_games": p["last_games"],
            "last10": _clean(l10, 2), "last5": _clean(l5, 2)}


def _market(m):
    mk, rows = m["market"], m["rows"]
    return {"market_id": mk["market_id"], "question": mk.get("question"), "type": mk["market_type"], "line": mk.get("line"),
            "liquidity": _num(mk.get("liquidity") or 0.0, 0), "bid_ask": mk.get("bid_ask"), "outcomes": mk["outcomes"], "prices": mk["prices"],
            "rows": [_clean(r) for r in rows] if rows else None}


def fair_markets(S, home, away):
    rows = [{"type": "spread", "label": f"{home} win", "p": S["p_home"]}, {"type": "spread", "label": "Draw", "p": S["p_draw"]},
            {"type": "spread", "label": f"{away} win", "p": S["p_away"]},
            {"type": "spread", "label": f"{home} -1.5", "p": p_cover(S, True, -1.5)}, {"type": "spread", "label": f"{away} -1.5", "p": p_cover(S, False, -1.5)}]
    rows += [{"type": "total", "label": f"Over {line}", "p": p_total_over(S, line)} for line in (1.5, 2.5, 3.5)]
    rows.append({"type": "total", "label": "Both teams to score", "p": p_btts(S)})
    return [dict(r, p=round(r["p"], 3)) for r in rows]


def _ref_text(ref, home, away):
    if not ref or (ref.get("p_home") is None and ref.get("total") is None):
        return "none stored"
    parts = []
    if ref.get("p_home") is not None:
        parts.append(f"{home} {100 * ref['p_home']:.0f}% · draw {100 * ref['p_draw']:.0f}% · {away} {100 * ref['p_away']:.0f}%")
    if ref.get("total") is not None:
        parts.append(f"expected goals {ref['total']:.2f}")
    return f"{ref.get('source') or 'market'}: " + " · ".join(parts) + " (margin removed)"


def _sim(s, names):
    """Simulation block for the page: probabilities, likely scores, scorers, who is missing."""
    side = lambda k: {"team": s["sides"][k]["team"], "name": names.get(s["sides"][k]["team"], s["sides"][k]["team"]),
                      "n": s["sides"][k]["form"]["n"], "record": "".join(s["sides"][k]["form"]["record"]),
                      "gf": s["sides"][k]["form"]["gf"], "ga": s["sides"][k]["form"]["ga"],
                      "squad_factor": round(s["sides"][k]["squad_factor"], 3),
                      "missing": [{"player": m["player"], "note": m["note"], "share": round(m["share"], 2)} for m in s["sides"][k]["missing"]],
                      "scorers": [{"player": r["player"], "p": round(r["p_score"], 3)} for r in s["scorers"][k]]}
    return {"runs": s["runs"], "exp_home": round(s["exp_home"], 2), "exp_away": round(s["exp_away"], 2), "p_home": round(s["p_home"], 3),
            "p_draw": round(s["p_draw"], 3), "p_away": round(s["p_away"], 3), "over15": round(s["over15"], 3), "over25": round(s["over25"], 3),
            "over35": round(s["over35"], 3), "btts": round(s["btts"], 3), "home_cs": round(s["home_clean_sheet"], 3),
            "away_cs": round(s["away_clean_sheet"], 3), "scores": [[h, a, round(p, 3)] for h, a, p in s["scores"]],
            "home": side("home"), "away": side("away"), "notes": s["notes"]}


def build_payload(store: Store, days_ahead=None):
    ctx = build_context(store)
    names = ctx["names"]
    results = [analyze_game(store, g, ctx, record=False) for g in upcoming(store, days_ahead)]
    stored = store.pick_keys()
    backfilling = backfill_left(store)
    chosen = {(p["game_id"], p["market_id"]) for p in select_daily([p for r in results for p in r["picks"]])}
    games = []
    for r in results:
        g, pred, S = r["game"], r["pred"], r["S"]
        mo, home, away = pred["model_only"], g["home"], g["away"]
        lg_label = league_label(ctx, g["league"])
        full = r["full"]
        games.append({
            "game": dict(g, league_label=lg_label), "home_name": names.get(home, home), "away_name": names.get(away, away),
            "league_label": lg_label, "priced": full, "top": g["league"] in TOP_SET,
            "pred": _clean({"exp_home_pts": pred["exp_home"], "exp_away_pts": pred["exp_away"], "exp_margin": pred["exp_home"] - pred["exp_away"],
                            "exp_total": pred["exp_total"], "p_home_win": pred["p_home"], "p_draw": pred["p_draw"], "p_away": pred["p_away"],
                            "anchor_weight": pred["anchor_weight"],
                            "notes": [lg_label] + pred["notes"] + (["results still loading: ratings are provisional and no picks are logged yet"] if backfilling else [])}),
            "model_only": _clean({"exp_home_pts": mo["exp_home"], "exp_away_pts": mo["exp_away"], "exp_margin": mo["exp_home"] - mo["exp_away"],
                                  "exp_total": mo["exp_total"], "p_home_win": mo["p_home"], "p_draw": mo["p_draw"], "p_away": mo["p_away"]}),
            "ref": {"provider": r["ref"].get("source") or "market", "total": r["ref"].get("total")} if r["ref"].get("source") else None,
            "ref_text": _ref_text(r["ref"], home, away),
            "ref_probs": {"p_home": round(r["ref"]["p_home"], 3)} if r["ref"].get("p_home") is not None else None,
            "sim": _sim(r["sim"], names),
            "profiles": {t: _profile(p) for t, p in r["profiles"].items()}, "issues": r["issues"],
            "ratings": {t: ({"bars": [["Attack", round(100 * (v.get("att") or 0), 1), True], ["Defence", round(-100 * (v.get("def") or 0), 1), True]],
                             "n": v.get("n", 0)} if v else None) for t, v in r["ratings"].items()},
            "rest": r["rest"], "injuries": [],
            # squad tables travel only with priced matches; every match still has its simulation and team form
            "rotations": {t: ([_rotation_entry(p) for p in ps[:14]] if full else []) for t, ps in r["rotations"].items()},
            "fair": fair_markets(S, home, away), "markets": [_market(m) for m in r["markets"] if m["rows"]],
            "unpriced_types": sorted({m["market"]["market_type"] for m in r["markets"] if not m["rows"]}),
            "picks": [_clean(p) for p in r["picks"] if (p["game_id"], p["market_id"]) in chosen and (p["game_id"], p["market_id"]) in stored],
            "props": _clean(r["prop_items"]), "lines": r["lines_table"], "books": r["books"], "profile_source": r["profile_source"],
        })
    teams = {}
    for r in results:
        if not r["full"]:
            continue
        for t in (r["game"]["home"], r["game"]["away"]):
            if t in teams:
                continue
            v = ctx["ratings"].get(t)
            teams[t] = {"name": names.get(t, t), "rating": ({"off": round(100 * v["att"], 1), "def": round(100 * v["def"], 1), "pace": 0} if v else None),
                        "rotation": [_rotation_entry(p) for p in team_rotation(ctx, t, top_n=14)]}
    b, m = SETTINGS.betting, SETTINGS.model
    hist = [dict(p, matchup=f"{p['away']} @ {p['home']}") for p in store.pick_history()]
    leagues = {}
    for g in games:
        leagues[g["league_label"]] = leagues.get(g["league_label"], 0) + 1
    featured = []
    for slug in TOP_LEAGUES:
        label = league_label(ctx, slug)
        mine = [g for g in games if g["game"]["league"] == slug]
        last = store.conn.execute("SELECT MAX(date_et) FROM games WHERE league=? AND completed=1", (slug,)).fetchone()[0]
        if not mine and not last:
            continue                                         # out of season or not running this year
        featured.append({"label": label, "n": len(mine), "priced": sum(1 for g in mine if g["priced"]),
                         "next": min((g["game"]["date_utc"] for g in mine), default=None), "last": last})
    return {
        "sport": "soccer", "sport_label": "Football", "generated_at": datetime.now(ET).isoformat(timespec="minutes"),
        "season_label": (lambda d: f"{d.year if d.month >= 7 else d.year - 1}-{str((d.year if d.month >= 7 else d.year - 1) + 1)[2:]}")(datetime.now(ET)), "n_cur_games": ctx["n_games"], "n_prior_games": 0,
        "leagues": dict(sorted(leagues.items(), key=lambda x: -x[1])), "local_time": True, "searchable": True,
        "featured": featured, "lookahead_days": SETTINGS.lookahead_days,
        "n_priced": sum(1 for g in games if g["priced"]),
        "stat_names": STAT_NAMES, "stats_order": ["g", "sot", "sh", "a"], "minutes_key": "min", "minutes_label": "Min",
        "card_stats": [["g", "G"], ["a", "A"], ["sh", "SH"], ["sot", "SOT"]],
        "rotation_cols": [["min", "Min"], ["g", "G"], ["a", "A"], ["sh", "SH"], ["sot", "SOT"]],
        "prev_cols": [["min", "Min"], ["g", "G"], ["a", "A"], ["sh", "SH"], ["sot", "SOT"]],
        "score_label": "goals",
        "no_props_note": "Polymarket's football player markets are mostly unfunded, so the player lines here are our fair prices for standard lines. "
                         "Compare them with your book's odds. Line-ups are not known in advance: check the team sheet before using any player line.",
        "later_note": "No player lines for this match: either it has no Polymarket prices yet, ESPN publishes no line-ups for this competition, "
                      "or its line-up history is still loading. Open it from the Games tab for the simulation and team form.",
        "config": {"bankroll": b.bankroll, "edge_threshold": b.edge_threshold, "prob_floor": b.prob_floor, "min_liquidity": b.min_liquidity,
                   "kelly_fraction": b.kelly_fraction, "max_stake_pct": b.max_stake_pct, "anchor_cap": m.anchor_cap, "anchor_games": m.anchor_games},
        "league": _clean(ctx["lg"].get("_all") or {}), "games": games, "teams": teams, "team_names": {t: names.get(t, t) for t in teams},
        "picks_history": hist, "perf": _clean(performance(store)),
    }


def export_json(store: Store, path, days_ahead=None):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(build_payload(store, days_ahead), f)
    return path
