"""Dashboard payload for the football board (read-only). Uses the generic shape the shared
dashboard page understands: stat names and table columns travel in the payload."""

import json
from datetime import datetime

from .analyst import players as pl
from .config import LEAGUES, SETTINGS
from .ingest.espn import ET
from .model import p_btts, p_cover, p_total_over
from .pipeline import analyze_game, build_context, performance, upcoming
from .scanner import select_daily
from .storage import Store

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


def build_payload(store: Store, days_ahead=None):
    ctx = build_context(store)
    names = ctx["names"]
    results = [analyze_game(store, g, ctx, record=False) for g in upcoming(store, days_ahead)]
    stored = store.pick_keys()
    chosen = {(p["game_id"], p["market_id"]) for p in select_daily([p for r in results for p in r["picks"]])}
    games = []
    for r in results:
        g, pred, S = r["game"], r["pred"], r["S"]
        mo, home, away = pred["model_only"], g["home"], g["away"]
        lg_label = LEAGUES.get(g["league"], {}).get("label", g["league"])
        games.append({
            "game": dict(g, league_label=lg_label), "home_name": names.get(home, home), "away_name": names.get(away, away),
            "pred": _clean({"exp_home_pts": pred["exp_home"], "exp_away_pts": pred["exp_away"], "exp_margin": pred["exp_home"] - pred["exp_away"],
                            "exp_total": pred["exp_total"], "p_home_win": pred["p_home"], "p_draw": pred["p_draw"], "p_away": pred["p_away"],
                            "anchor_weight": pred["anchor_weight"], "notes": [lg_label] + pred["notes"]}),
            "model_only": _clean({"exp_home_pts": mo["exp_home"], "exp_away_pts": mo["exp_away"], "exp_margin": mo["exp_home"] - mo["exp_away"],
                                  "exp_total": mo["exp_total"], "p_home_win": mo["p_home"], "p_draw": mo["p_draw"], "p_away": mo["p_away"]}),
            "ref": {"provider": r["ref"].get("source") or "market", "total": r["ref"].get("total")} if r["ref"].get("source") else None,
            "ref_text": _ref_text(r["ref"], home, away),
            "ref_probs": {"p_home": round(r["ref"]["p_home"], 3)} if r["ref"].get("p_home") is not None else None,
            "profiles": {t: _profile(p) for t, p in r["profiles"].items()}, "issues": r["issues"],
            "ratings": {t: ({"bars": [["Attack", round(100 * (v.get("att") or 0), 1), True], ["Defence", round(-100 * (v.get("def") or 0), 1), True]],
                             "n": v.get("n", 0)} if v else None) for t, v in r["ratings"].items()},
            "rest": r["rest"], "injuries": [], "rotations": {t: [_rotation_entry(p) for p in ps] for t, ps in r["rotations"].items()},
            "fair": fair_markets(S, home, away), "markets": [_market(m) for m in r["markets"]],
            "picks": [_clean(p) for p in r["picks"] if (p["game_id"], p["market_id"]) in chosen and (p["game_id"], p["market_id"]) in stored],
            "props": _clean(r["prop_items"]), "lines": r["lines_table"], "books": r["books"], "profile_source": r["profile_source"],
        })
    domestic = {t for t, lg in ctx["team_league"].items() if not lg.startswith("uefa.")} | {g["game"][k] for g in games for k in ("home", "away")}
    teams = {}
    for t in sorted(domestic):
        v = ctx["ratings"].get(t)
        teams[t] = {"name": names.get(t, t), "rating": ({"off": round(100 * v["att"], 1), "def": round(100 * v["def"], 1), "pace": 0} if v else None),
                    "rotation": [_rotation_entry(p) for p in pl.team_rotation(ctx["by_player"], t, top_n=14)]}
    b, m = SETTINGS.betting, SETTINGS.model
    hist = [dict(p, matchup=f"{p['away']} @ {p['home']}") for p in store.pick_history()]
    return {
        "sport": "soccer", "sport_label": "Football", "generated_at": datetime.now(ET).isoformat(timespec="minutes"),
        "season_label": f"{ctx['season'] - 1}-{str(ctx['season'])[2:]}", "n_cur_games": ctx["n_games"], "n_prior_games": 0,
        "leagues": {k: v["label"] for k, v in LEAGUES.items()},
        "stat_names": STAT_NAMES, "stats_order": ["g", "sot", "sh", "a"], "minutes_key": "min", "minutes_label": "Min",
        "card_stats": [["g", "G"], ["a", "A"], ["sh", "SH"], ["sot", "SOT"]],
        "rotation_cols": [["min", "Min"], ["g", "G"], ["a", "A"], ["sh", "SH"], ["sot", "SOT"]],
        "prev_cols": [["min", "Min"], ["g", "G"], ["a", "A"], ["sh", "SH"], ["sot", "SOT"]],
        "score_label": "goals",
        "no_props_note": "Polymarket's football player markets are mostly unfunded, so the player lines here are our fair prices for standard lines. "
                         "Compare them with your book's odds. Line-ups are not known in advance: check the team sheet before using any player line.",
        "config": {"bankroll": b.bankroll, "edge_threshold": b.edge_threshold, "prob_floor": b.prob_floor, "min_liquidity": b.min_liquidity,
                   "kelly_fraction": b.kelly_fraction, "max_stake_pct": b.max_stake_pct, "anchor_cap": m.anchor_cap, "anchor_games": m.anchor_games},
        "league": _clean(ctx["lg"].get("_all") or {}), "games": games, "teams": teams, "team_names": {t: names.get(t, t) for t in teams},
        "picks_history": hist, "perf": _clean(performance(store)),
    }


def export_json(store: Store, path, days_ahead=None):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(build_payload(store, days_ahead), f)
    return path
