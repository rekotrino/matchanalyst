"""update (ingest) -> analyze (ratings, score model, market anchor, scan, picks) -> grade."""

import time
from datetime import date, datetime, timedelta, timezone

from nba_analyst.odds.ladders import build_prop_items

from .analyst import players as pl
from .analyst.teams import build_lines, flag_issues, league_averages, rest_info, strength_ratings, team_profile
from .config import LEAGUES, SETTINGS
from .ingest import espn, polymarket
from .model import american_to_prob, anchor, devig, summarize, total_from_over
from .scanner import PROP_STATS, lines_table, make_prob_fn, pm_quotes, price_markets, scan, select_daily, settle
from .storage import Store


def season_start(today=None):
    today = today or espn.today_et()
    y = today.year if today.month >= SETTINGS.season_start_month else today.year - 1
    return date(y, SETTINGS.season_start_month, 1)


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------

def update(store: Store, max_summaries=150, leagues=None, log=print):
    today = espn.today_et()
    start, end = season_start(today), today + timedelta(days=SETTINGS.lookahead_days)
    leagues = leagues or list(LEAGUES)
    budget = max(20, SETTINGS.max_days_per_run // max(1, len(leagues)))
    for lg in leagues:
        done = store.days_done(lg)
        fresh_from = today - timedelta(days=SETTINGS.recheck_days)
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        live = [d for d in days if d >= fresh_from]
        backlog = sorted((d for d in days if d < fresh_from and str(d) not in done), reverse=True)
        n_games = errors = 0
        for d in live + backlog[:max(0, budget - len(live))]:
            try:
                games, stats, ref = espn.fetch_day(lg, d)
            except Exception as e:  # noqa: BLE001
                errors += 1
                if errors <= 3:
                    log(f"  ! {lg} {d}: {e}")
                continue
            rows = {}
            for g in games:
                rows[g["game_id"]] = store.upsert_game(g)
            for s in stats:
                store.upsert_team_stats(rows[s["game_id"]], s["side"], s)
            for r in ref:
                store.add_reference_odds(r)
            n_games += len(games)
            if d < fresh_from:
                store.mark_day(lg, d)
            time.sleep(0.05)
        store.commit()
        left = max(0, len(backlog) - max(0, budget - len(live)))
        log(f"[update] {lg}: {n_games} matches from {min(len(live) + len(backlog), budget)} days" + (f", {left} older days still to back-fill" if left else "")
            + (f", {errors} failed requests" if errors else ""))

    missing = [g for g in store.games_missing_summary() if g["league"] in leagues]
    log(f"[update] line-ups to fetch: {len(missing)} (max {max_summaries} this run, newest first)")
    for i, g in enumerate(missing[:max_summaries]):
        try:
            rows = espn.fetch_summary(g["league"], g["game_id"])
        except Exception as e:  # noqa: BLE001
            log(f"  ! summary {g['game_id']}: {e}")
            continue
        for r in rows:
            side = r.pop("side")
            store.upsert_player(dict(r, team=g[side]) if side in ("home", "away") else dict(r, team="?"))
        store.mark_summary(g["game_id"], len(rows))
        if (i + 1) % 25 == 0:
            store.commit()
        time.sleep(0.1)
    store.commit()

    names = store.team_names()
    window = store.games_upcoming(str(today - timedelta(days=1)), str(end))
    for lg in leagues:
        series = LEAGUES[lg].get("pm_series")
        cands = [dict(g, home_name=names.get(g["home"], g["home"]), away_name=names.get(g["away"], g["away"])) for g in window if g["league"] == lg]
        if not series or not cands:
            continue
        try:
            groups = polymarket.fetch_series(series)
        except Exception as e:  # noqa: BLE001
            log(f"  ! polymarket {lg}: {e}")
            continue
        matched, taken = 0, set()
        for grp in groups.values():
            if not grp["markets"]:
                continue
            g = polymarket.match_game(grp, [c for c in cands if c["game_id"] not in taken])
            if not g:
                continue
            taken.add(g["game_id"])
            markets = polymarket.label_markets(grp, g)
            store.add_pm_markets(g["game_id"], grp["slug"], markets)
            store.add_quotes(pm_quotes(g, [dict(m, fetched_at=None) for m in markets]))
            matched += 1
        store.commit()
        log(f"[update] {lg}: Polymarket matched {matched} of {len(cands)} upcoming matches ({len(groups)} listed)")
    store.prune_odds()
    store.commit()


# ---------------------------------------------------------------------------
# analyze
# ---------------------------------------------------------------------------

def build_context(store: Store):
    start = str(season_start())
    lines = [l for l in build_lines(store.team_lines()) if l["date"] >= start]
    lg = league_averages(lines)
    team_league = store.team_leagues()
    ratings = strength_ratings(lines, lg, team_league) if lines else {}
    played = {}
    for l in lines:
        played[l["team"]] = played.get(l["team"], 0) + 1
    by_player = pl.player_games([r for r in store.player_stats() if r["date_et"] >= start])
    return {"season": season_start().year + 1, "lines": lines, "lg": lg, "team_league": team_league, "ratings": ratings,
            "games_played": played, "by_player": by_player, "names": store.team_names(), "n_games": len(lines) // 2}


def _lg(ctx, team=None, league=None):
    lg = ctx["lg"]
    return lg.get(league) or lg.get(ctx["team_league"].get(team)) or lg.get("_all") or {}


def market_reference(markets, ref, cfg=None):
    """What the market says: {p_home, p_draw, p_away, total, source}. Polymarket's 1X2 when it is liquid
    (the three Yes prices, normalised), else the sportsbook line ESPN carries."""
    cfg = cfg or SETTINGS.model
    out = {"p_home": None, "p_draw": None, "p_away": None, "total": None, "source": None}
    ml = {m["sel"]: m for m in markets if m["market_type"] == "moneyline" and m.get("sel") in ("home", "draw", "away")}
    if len(ml) == 3 and min((m.get("liquidity") or 0) for m in ml.values()) >= cfg.anchor_min_liquidity:
        mids = [ml[k]["prices"][0 if str(ml[k]["outcomes"][0]).lower() == "yes" else 1] for k in ("home", "draw", "away")]
        p = devig(*mids)
        if p and 0.85 <= sum(mids) <= 1.15:
            out.update(p_home=p[0], p_draw=p[1], p_away=p[2], source="Polymarket")
    if out["p_home"] is None and ref and ref.get("ml_home") is not None and ref.get("ml_away") is not None and ref.get("ml_draw") is not None:
        p = devig(american_to_prob(ref["ml_home"]), american_to_prob(ref["ml_draw"]), american_to_prob(ref["ml_away"]))
        if p:
            out.update(p_home=p[0], p_draw=p[1], p_away=p[2], source=ref.get("provider"))
    tots = [m for m in markets if m["market_type"] == "totals" and m.get("line") is not None and (m.get("liquidity") or 0) >= cfg.anchor_min_liquidity]
    if tots:
        def over_mid(m):
            i = 0 if str(m["outcomes"][0]).lower() == "over" else 1
            return m["prices"][i] / max(1e-9, m["prices"][0] + m["prices"][1])
        m = min(tots, key=lambda x: abs(over_mid(x) - 0.5))
        out["total"] = total_from_over(m["line"], min(0.97, max(0.03, over_mid(m))))
        out["source"] = out["source"] or "Polymarket"
    elif ref and ref.get("total") is not None:
        po = devig(american_to_prob(ref.get("over_odds")), american_to_prob(ref.get("under_odds")))
        out["total"] = total_from_over(ref["total"], po[0] if po else 0.5)
        out["source"] = out["source"] or ref.get("provider")
    return out


def build_ladders(g, ctx, S, rotations, profiles):
    """{(player_lower, stat): entry} for every squad regular: Poisson projection from per-90 rates and expected minutes."""
    home, away = g["home"], g["away"]
    fns = {}
    for team in (home, away):
        opp = away if team == home else home
        lgt = _lg(ctx, team)
        exp_goals = S["exp_home"] if team == home else S["exp_away"]
        season_gf = profiles[team]["season"]["gf"]
        goal_factor = max(0.6, min(1.6, exp_goals / season_gf)) if season_gf else 1.0
        opp_sa, lg_sa = profiles[opp]["last10"].get("sa"), lgt.get("sa")
        shot_factor = max(0.85, min(1.15, (opp_sa / lg_sa) ** 0.5)) if opp_sa and lg_sa else 1.0
        for p in rotations[team]:
            games = [x for x in ctx["by_player"].get(p["player_id"], []) if x["team"] == team]
            if len(games) < SETTINGS.betting.prop_min_games or p["position"] == "G":
                continue
            flags = []
            if p["starter_rate"] < 0.6:
                flags.append("not a regular starter")
            for stat in ("g", "a", "sh", "sot"):
                factor = goal_factor if stat in ("g", "a") else shot_factor
                proj = pl.projection(games, stat, factor)
                if not proj:
                    continue
                fns[(p["player"].lower(), stat)] = {
                    "p_fn": (lambda line, gm=games, st=stat, pj=proj: pl.blended_p_over(gm, st, line, pj)),
                    "hit_fn": (lambda line, n, gm=games, st=stat: pl.hit_rate(gm, st, line, n)),
                    "player_id": p["player_id"], "player": p["player"], "team": team, "opp": opp, "position": p["position"],
                    "proj": proj, "proj_raw": proj["mean"] / (factor or 1), "recent": [x.get(stat) or 0 for x in p["recent"]],
                    "l10": round(p["last10"][stat], 2), "l5": round(p["last5"][stat], 2), "season": round(p["season"][stat], 2),
                    "l10_sd": p["last10"].get(stat + "_sd"), "matchup": round(factor, 3), "rate60": None,
                    "n": len(games), "flags": flags}
    return fns


def analyze_game(store: Store, g, ctx, record=True):
    home, away = g["home"], g["away"]
    lgh, lga, lgg = _lg(ctx, home), _lg(ctx, away), _lg(ctx, league=g["league"])
    ratings, cfg = ctx["ratings"], SETTINGS.model
    rh, ra = ratings.get(home) or {"att": 0.0, "def": 0.0}, ratings.get(away) or {"att": 0.0, "def": 0.0}
    hf = lgg.get("home_factor") or cfg.home_factor
    import math
    lh = min(4.5, max(0.2, (lgh.get("gf") or cfg.league_gpg) * math.exp(rh["att"] + ra["def"]) * hf))
    la = min(4.5, max(0.2, (lga.get("gf") or cfg.league_gpg) * math.exp(ra["att"] + rh["def"]) / hf))
    raw = summarize(lh, la)
    markets = store.latest_pm_markets(g["game_id"])
    ref_row = store.latest_reference_odds(g["game_id"])
    ref = market_reference(markets, ref_row)
    gp = min(ctx["games_played"].get(home, 0), ctx["games_played"].get(away, 0))
    lh2, la2, w = anchor(lh, la, ref, gp)
    S = summarize(lh2, la2)
    rest = {t: rest_info(ctx["lines"], t, g["date_et"]) for t in (home, away)}
    notes = [f"{t} played {rest[t]['rest_days']} days ago" for t in (home, away) if rest[t]["rest_days"] is not None and rest[t]["rest_days"] <= 3]
    if ref["p_home"] is None and ref["total"] is None:
        notes.append("no market reference stored: these are pure model numbers")
    pred = {"exp_home": S["exp_home"], "exp_away": S["exp_away"], "exp_total": S["exp_total"], "p_home": S["p_home"], "p_draw": S["p_draw"],
            "p_away": S["p_away"], "anchor_weight": w, "notes": notes,
            "model_only": {"exp_home": raw["exp_home"], "exp_away": raw["exp_away"], "exp_total": raw["exp_total"],
                           "p_home": raw["p_home"], "p_draw": raw["p_draw"], "p_away": raw["p_away"]}}
    if record:
        store.add_prediction(g["game_id"], pred, {"ratings": {home: ratings.get(home), away: ratings.get(away)}, "reference": ref, "anchor_weight": w})
    profiles = {t: team_profile(ctx["lines"], t) for t in (home, away)}
    issues = {t: flag_issues(profiles[t], _lg(ctx, t)) for t in (home, away)}
    rotations = {t: pl.team_rotation(ctx["by_player"], t) for t in (home, away)}
    fns = build_ladders(g, ctx, S, rotations, profiles)
    quotes = pm_quotes(g, markets) + store.latest_quotes(g["game_id"], exclude_book="polymarket")
    prob = make_prob_fn(g, S, fns)
    prop_items = build_prop_items(g, fns, quotes, SETTINGS.standard_lines, SETTINGS.betting, lambda st: pl.STAT_LABEL.get(st, st), set(),
                                  flags_for=lambda e: e.get("flags", []))
    _cands, picks = scan(g, quotes, prob)
    return {"game": g, "pred": pred, "S": S, "profiles": profiles, "issues": issues, "rest": rest, "prop_items": prop_items,
            "lines_table": lines_table(g, quotes, prob), "books": sorted({q.book for q in quotes}), "quotes": quotes,
            "rotations": rotations, "ref": ref, "ref_row": ref_row, "markets": price_markets(g, markets, prob), "picks": picks,
            "ratings": {home: ratings.get(home), away: ratings.get(away)},
            "profile_source": f"this season ({ctx['n_games']} matches rated)"}


def upcoming(store: Store, days_ahead=None):
    today = espn.today_et()
    end = today + timedelta(days=days_ahead if days_ahead is not None else SETTINGS.lookahead_days)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")
    return [g for g in store.games_upcoming(str(today - timedelta(days=1)), str(end)) if g["date_utc"][:16] > now]


def analyze(store: Store, days_ahead=None, log=print):
    ctx = build_context(store)
    log(f"[analyze] season {ctx['season'] - 1}-{str(ctx['season'])[2:]}: {ctx['n_games']} matches, {len(ctx['ratings'])} clubs rated, "
        f"{len(ctx['by_player'])} players")
    results = [analyze_game(store, g, ctx) for g in upcoming(store, days_ahead)]
    have = store.pick_keys()
    chosen = select_daily([p for r in results for p in r["picks"]])
    new = 0
    for p in chosen:
        if (p["game_id"], p["market_id"]) not in have:
            store.add_pick(dict(p, mode="paper"))     # price and line are locked the first time a pick appears
            new += 1
    store.commit()
    ids = {(p["game_id"], p["market_id"]) for p in chosen}
    for r in results:
        r["picks"] = [p for p in r["picks"] if (p["game_id"], p["market_id"]) in ids]
    log(f"[analyze] {len(results)} upcoming matches, {len(chosen)} picks on the board ({new} new)")
    return ctx, results


# ---------------------------------------------------------------------------
# grade
# ---------------------------------------------------------------------------

def grade(store: Store, log=print):
    n = 0
    for p in store.open_picks():
        if not p["completed"] or p["home_score"] is None:
            if (p.get("status") or "") in ("STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_ABANDONED"):
                store.grade_pick(p["pick_id"], "void", 0.0, None, None)
                n += 1
            continue
        if p["market_type"] in PROP_STATS:
            name = (p.get("player") or "").lower()
            rows = store.game_player_stats(p["game_id"])
            if not rows:
                continue                                  # line-ups not ingested yet
            row = next((r for r in rows if r["player"].lower() == name), None) or \
                next((r for r in rows if r["player"].lower().split()[-1] == name.split()[-1]), None)
            result, actual = settle(p, p["home_score"], p["away_score"], row)
        elif p["finish"] != espn.FULL_TIME:
            result, actual = "void", None                 # extra time / penalties: the 90-minute score is not stored
        else:
            result, actual = settle(p, p["home_score"], p["away_score"])
        pnl = round(p["stake"] * (1 - p["price"]) / p["price"], 2) if result == "win" else (-p["stake"] if result == "loss" else 0.0)
        closing = store.closing_quote(p["game_id"], p.get("book") or "polymarket", p["market_type"], p["outcome"], p["line"], p.get("player"), p["date_utc"])
        store.grade_pick(p["pick_id"], result, pnl, closing, actual)
        n += 1
    store.commit()
    log(f"[grade] graded {n} picks")
    return n


def performance(store: Store):
    hist = [p for p in store.pick_history() if p["result"] in ("win", "loss")]
    if not hist:
        return {"n": 0}
    n, wins = len(hist), sum(1 for p in hist if p["result"] == "win")
    pnl, staked = sum(p["pnl"] or 0 for p in hist), sum(p["stake"] for p in hist)
    clv = [p["closing_price"] - p["price"] for p in hist if p["closing_price"] is not None]
    return {"n": n, "wins": wins, "hit_rate": wins / n, "avg_prob": sum(p["our_prob"] for p in hist) / n, "pnl": pnl,
            "roi": pnl / staked if staked else 0, "avg_clv": sum(clv) / len(clv) if clv else None, "n_clv": len(clv)}
