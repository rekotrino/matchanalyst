"""update (ingest) -> analyze (ratings, score model, market anchor, scan, picks) -> grade."""

import math
import time
from datetime import date, datetime, timedelta, timezone

from nba_analyst.odds.ladders import build_prop_items

from .analyst import players as pl
from .analyst.teams import build_lines, flag_issues, league_averages, rest_info, strength_ratings, team_profile
from .config import POLYMARKET_SOCCER_TAG, SETTINGS, SHORT_LABELS
from .ingest import espn, polymarket
from .model import american_to_prob, anchor, devig, summarize, total_from_over
from . import sim as simm
from .scanner import PROP_STATS, lines_table, make_prob_fn, pm_quotes, price_markets, scan, select_daily, settle
from .storage import Store


def window_start(today=None):
    return (today or espn.today_et()) - timedelta(days=SETTINGS.lookback_days)


def _named(games, names):
    return [dict(g, home_name=names.get(g["home"], g["home"]), away_name=names.get(g["away"], g["away"])) for g in games]


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------

def update(store: Store, max_summaries=300, log=print):
    today = espn.today_et()
    start, end = window_start(today), today + timedelta(days=SETTINGS.lookahead_days)
    now = datetime.now(timezone.utc)
    now_s = now.strftime("%Y-%m-%dT%H:%M")

    # 1. competitions
    try:
        store.set_leagues(espn.fetch_leagues())
        store.commit()
    except Exception as e:  # noqa: BLE001
        log(f"  ! league list: {e}")
    leagues = store.leagues()

    # 2. fixtures and results: one request per day covers every competition
    done = store.days_done("all")
    fresh_from = today - timedelta(days=SETTINGS.recheck_days)
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    live = [d for d in days if d >= fresh_from]
    backlog = sorted((d for d in days if d < fresh_from and str(d) not in done), reverse=True)
    take = backlog[:SETTINGS.max_days_per_run]
    n_games = errors = 0
    seen_leagues = set()
    for d in live + take:
        try:
            games, stats, ref = espn.fetch_day(d, leagues)
        except Exception as e:  # noqa: BLE001
            errors += 1
            if errors <= 3:
                log(f"  ! scoreboard {d}: {e}")
            continue
        rows = {}
        for g in games:
            rows[g["game_id"]] = store.upsert_game(g)
            seen_leagues.add(g["league"])
        for s in stats:
            store.upsert_team_stats(rows[s["game_id"]], s["side"], s)
        for r in ref:
            if rows[r["game_id"]]["date_utc"][:16] > now_s:
                store.add_reference_odds(r)
        n_games += len(games)
        if d < fresh_from:
            store.mark_day("all", d)
        store.commit()
        time.sleep(0.05)
    left = len(backlog) - len(take)
    log(f"[update] {n_games} matches in {len(seen_leagues)} competitions from {len(live) + len(take)} days"
        + (f"; {left} older days still to back-fill" if left else "") + (f"; {errors} failed requests" if errors else ""))

    names = store.team_names()
    upcoming_games = [g for g in store.games_upcoming(str(today - timedelta(days=1)), str(end)) if g["date_utc"][:16] > now_s]

    # 3. Polymarket: every football match it lists in the window, paired by kick-off and club names
    try:
        groups = polymarket.fetch_window(POLYMARKET_SOCCER_TAG, now, now + timedelta(days=SETTINGS.market_days))
        pairs, unmatched = polymarket.match_all(list(groups.values()), _named(upcoming_games, names))
        by_lg = {}
        for grp, g in pairs:
            markets = polymarket.label_markets(grp, g)
            store.set_pm_markets(g["game_id"], grp["slug"], markets)
            store.set_quotes(g["game_id"], "polymarket", pm_quotes(g, [dict(m, fetched_at=None) for m in markets]))
            by_lg[g["league"]] = by_lg.get(g["league"], 0) + 1
        store.commit()
        miss = {}
        for grp in unmatched:
            c = grp["slug"].split("-")[0]
            miss[c] = miss.get(c, 0) + 1
        log(f"[update] Polymarket: {len(pairs)} of {len(pairs) + len(unmatched)} listed matches paired with a fixture ("
            + ", ".join(f"{k} {v}" for k, v in sorted(by_lg.items(), key=lambda x: -x[1])) + ")"
            + (f"; no fixture data for: " + ", ".join(f"{k} {v}" for k, v in sorted(miss.items(), key=lambda x: -x[1])) if miss else ""))
    except Exception as e:  # noqa: BLE001
        log(f"  ! polymarket: {e}")

    # 4. line-ups: the last N matches of every side with a fixture coming up (priced matches first, then by kick-off)
    priced = store.games_with_markets()
    order = sorted(upcoming_games, key=lambda g: (g["game_id"] not in priced, g["date_utc"]))
    no_lineups = store.leagues_without_lineups()
    tried = store.summaries_done()
    main_league = store.team_leagues(str(start))
    queue, queued, teams_in_order = [], set(), []
    for g in order:
        for t in (g["home"], g["away"]):
            if t in teams_in_order:
                continue
            teams_in_order.append(t)
            for pg in store.last_games(t, SETTINGS.lineup_games):
                if pg["game_id"] in tried or pg["game_id"] in queued or pg["league"] in no_lineups:
                    continue
                queued.add(pg["game_id"])
                queue.append(pg)
    got = 0
    for i, g in enumerate(queue[:max_summaries]):
        try:
            rows = espn.fetch_summary(g["league"], g["game_id"])
        except Exception as e:  # noqa: BLE001
            log(f"  ! summary {g['game_id']}: {e}")
            continue
        for r in rows:
            side = r.pop("side")
            if side in ("home", "away"):
                store.upsert_player(dict(r, team=g[side]))
        store.mark_summary(g["game_id"], len(rows))
        got += bool(rows)
        if (i + 1) % 25 == 0:
            store.commit()
        time.sleep(0.05)
    store.commit()
    log(f"[update] line-ups: fetched {min(len(queue), max_summaries)} of {len(queue)} wanted ({got} had line-ups)"
        + (f"; {len(no_lineups)} competitions publish none" if no_lineups else ""))

    # 5. current squads for those sides (once a day each)
    ids, ages = store.team_ids(), store.roster_ages()
    cutoff = (now - timedelta(hours=SETTINGS.roster_max_age_hours)).isoformat(timespec="seconds")
    n_ro = 0
    for t in teams_in_order:
        if n_ro >= SETTINGS.max_rosters_per_run:
            break
        lg, tid = main_league.get(t), ids.get(t)
        if not tid or not lg or lg in no_lineups or ages.get(tid, "") > cutoff:
            continue
        try:
            store.set_roster(tid, espn.fetch_roster(lg, tid))
        except Exception:  # noqa: BLE001
            store.set_roster(tid, [])                    # no squad list for this club; try again tomorrow
        n_ro += 1
        time.sleep(0.05)
    store.commit()
    if n_ro:
        log(f"[update] squads refreshed: {n_ro}")
    store.prune_games(str(start))
    store.prune_reference()
    store.commit()


# ---------------------------------------------------------------------------
# analyze
# ---------------------------------------------------------------------------

def build_context(store: Store):
    start = str(window_start())
    lines = build_lines(store.team_lines())
    lg = league_averages(lines)
    team_league = store.team_leagues(start)
    ratings = strength_ratings(lines, lg, team_league) if lines else {}
    by_team = {}
    for l in lines:
        by_team.setdefault(l["team"], []).append(l)
    by_player = pl.player_games(store.player_stats())
    players_of = {}
    for games in by_player.values():
        players_of.setdefault(games[-1]["team"], []).append(games)
    return {"lines": lines, "by_team": by_team, "lg": lg, "team_league": team_league, "ratings": ratings,
            "games_played": {t: len(v) for t, v in by_team.items()}, "by_player": by_player, "players_of": players_of,
            "names": store.team_names(), "team_ids": store.team_ids(), "rosters": store.rosters(),
            "league_names": store.league_names(), "priced": store.games_with_markets(), "n_games": len(lines) // 2}


def _lg(ctx, team=None, league=None):
    lg = ctx["lg"]
    return lg.get(league) or lg.get(ctx["team_league"].get(team)) or lg.get("_all") or {}


def league_label(ctx, slug):
    return SHORT_LABELS.get(slug) or ctx["league_names"].get(slug) or slug


def team_rotation(ctx, team, top_n=16):
    rows = []
    for games in ctx["players_of"].get(team, []):
        g = [x for x in games if x["team"] == team]
        if g:
            rows.append(pl.profile(g))
    rows.sort(key=lambda p: (p["games"] < 3, -p["last5"]["min"]))
    return rows[:top_n]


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
        roster = ctx["rosters"].get(ctx["team_ids"].get(team))
        for p in rotations[team]:
            games = [x for x in ctx["by_player"].get(p["player_id"], []) if x["team"] == team]
            if len(games) < SETTINGS.betting.prop_min_games or p["position"] == "G":
                continue
            flags = []
            if p["starter_rate"] < 0.6:
                flags.append("not a regular starter")
            if roster:
                ro = roster.get(p["player_id"])
                if ro is None:
                    flags.append("not in the current squad list")
                elif not ro.get("available"):
                    flags.append(f"listed {ro.get('note') or 'unavailable'}")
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


def run_simulation(g, ctx):
    """Form + squad simulation for one fixture (see sim.py)."""
    home, away = g["home"], g["away"]
    cfg = SETTINGS.model
    lgg = _lg(ctx, league=g["league"])
    hf = lgg.get("home_factor") or cfg.home_factor
    side = {}
    for t in (home, away):
        tl = ctx["by_team"].get(t, [])
        base = _lg(ctx, t).get("gf") or cfg.league_gpg
        form = simm.form_rating(tl, ctx["ratings"], base, hf)
        ids = [l["game_id"] for l in tl[-SETTINGS.sim.form_games:]]
        squad = simm.squad_view(ids, ctx["players_of"].get(t, []), ctx["rosters"].get(ctx["team_ids"].get(t)))
        side[t] = {"form": form, "squad": squad, "base": base}
    fh, fa = side[home], side[away]
    lh = fh["base"] * math.exp(fh["form"]["att"] + fa["form"]["def"]) * hf * fh["squad"]["factor"]
    la = fa["base"] * math.exp(fa["form"]["att"] + fh["form"]["def"]) / hf * fa["squad"]["factor"]
    lh, la = min(4.5, max(0.15, lh)), min(4.5, max(0.15, la))
    out = simm.simulate(g["game_id"], lh, la, {"home": fh["squad"], "away": fa["squad"]})
    out["lambda_home"], out["lambda_away"] = lh, la
    notes = []
    for t, s in ((home, fh), (away, fa)):
        n = s["form"]["n"]
        if n < 5:
            notes.append(f"{ctx['names'].get(t, t)}: only {n} recent matches stored, so the simulation leans on the league average")
        if not s["squad"]["lineups"]:
            notes.append(f"{ctx['names'].get(t, t)}: no line-up data, so no squad adjustment or scorers")
        elif not s["squad"]["known"]:
            notes.append(f"{ctx['names'].get(t, t)}: no current squad list, so recent players are assumed available")
    if ctx["team_league"].get(home) != ctx["team_league"].get(away):
        notes.append("the sides play in different competitions: their form is measured against different opposition and is not directly comparable")
    out["sides"] = {"home": {"team": home, "form": fh["form"], "squad_factor": fh["squad"]["factor"], "missing": fh["squad"]["missing"]},
                    "away": {"team": away, "form": fa["form"], "squad_factor": fa["squad"]["factor"], "missing": fa["squad"]["missing"]}}
    out["notes"] = notes
    return out


def analyze_game(store: Store, g, ctx, record=True, full=None):
    """full: price markets, build player ladders and scan for picks (matches with Polymarket prices);
    otherwise a light result with the model numbers and the simulation only."""
    home, away = g["home"], g["away"]
    full = (g["game_id"] in ctx["priced"]) if full is None else full
    lgh, lga, lgg = _lg(ctx, home), _lg(ctx, away), _lg(ctx, league=g["league"])
    ratings, cfg = ctx["ratings"], SETTINGS.model
    rh, ra = ratings.get(home) or {"att": 0.0, "def": 0.0}, ratings.get(away) or {"att": 0.0, "def": 0.0}
    hf = lgg.get("home_factor") or cfg.home_factor
    lh = min(4.5, max(0.2, (lgh.get("gf") or cfg.league_gpg) * math.exp(rh["att"] + ra["def"]) * hf))
    la = min(4.5, max(0.2, (lga.get("gf") or cfg.league_gpg) * math.exp(ra["att"] + rh["def"]) / hf))
    raw = summarize(lh, la)
    markets = store.latest_pm_markets(g["game_id"]) if full else []
    ref_row = store.latest_reference_odds(g["game_id"])
    ref = market_reference(markets, ref_row)
    has_ref = ref["p_home"] is not None
    cross = ctx["team_league"].get(home) != ctx["team_league"].get(away)
    gp = min(ctx["games_played"].get(home, 0), ctx["games_played"].get(away, 0))
    # ratings are relative to each club's own competition, so across competitions the market is used as it stands
    lh2, la2, w = anchor(lh, la, ref, 0 if (cross and has_ref) else gp)
    S = summarize(lh2, la2)
    th, ta = ctx["by_team"].get(home, []), ctx["by_team"].get(away, [])
    rest = {home: rest_info(th, home, g["date_et"]), away: rest_info(ta, away, g["date_et"])}
    notes = [f"{t} played {rest[t]['rest_days']} days ago" for t in (home, away) if rest[t]["rest_days"] is not None and rest[t]["rest_days"] <= 3]
    if not has_ref and ref["total"] is None:
        notes.append("no market reference stored: these are pure model numbers")
    if cross:
        notes.append("clubs from different competitions: ratings are not comparable" + (", so the market reference is used as it stands" if has_ref else ""))
    pred = {"exp_home": S["exp_home"], "exp_away": S["exp_away"], "exp_total": S["exp_total"], "p_home": S["p_home"], "p_draw": S["p_draw"],
            "p_away": S["p_away"], "anchor_weight": w, "notes": notes,
            "model_only": {"exp_home": raw["exp_home"], "exp_away": raw["exp_away"], "exp_total": raw["exp_total"],
                           "p_home": raw["p_home"], "p_draw": raw["p_draw"], "p_away": raw["p_away"]}}
    if record:
        store.add_prediction(g["game_id"], pred, {"ratings": {home: ratings.get(home), away: ratings.get(away)}, "reference": ref, "anchor_weight": w})
    profiles = {home: team_profile(th, home), away: team_profile(ta, away)}
    issues = {t: flag_issues(profiles[t], _lg(ctx, t)) for t in (home, away)}
    out = {"game": g, "full": full, "pred": pred, "S": S, "profiles": profiles, "issues": issues, "rest": rest, "ref": ref, "ref_row": ref_row,
           "ratings": {home: ratings.get(home), away: ratings.get(away)}, "sim": run_simulation(g, ctx),
           "profile_source": f"the last {SETTINGS.lookback_days} days ({ctx['n_games']:,} matches rated)",
           "prop_items": [], "lines_table": [], "books": [], "quotes": [], "markets": [], "picks": [],
           "rotations": {home: team_rotation(ctx, home), away: team_rotation(ctx, away)}}
    if not full:
        return out
    fns = build_ladders(g, ctx, S, out["rotations"], profiles)
    quotes = pm_quotes(g, markets) + store.latest_quotes(g["game_id"], exclude_book="polymarket")
    prob = make_prob_fn(g, S, fns)
    out["prop_items"] = build_prop_items(g, fns, quotes, SETTINGS.standard_lines, SETTINGS.betting, lambda st: pl.STAT_LABEL.get(st, st), set(),
                                         flags_for=lambda e: e.get("flags", []))
    # no picks without a market reference: an un-anchored model against a thin market is the false-edge pattern
    out["picks"] = scan(g, quotes, prob)[1] if has_ref else []
    out.update(lines_table=lines_table(g, quotes, prob), books=sorted({q.book for q in quotes}), quotes=quotes,
               markets=price_markets(g, markets, prob))
    return out


def upcoming(store: Store, days_ahead=None):
    today = espn.today_et()
    end = today + timedelta(days=days_ahead if days_ahead is not None else SETTINGS.lookahead_days)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")
    return [g for g in store.games_upcoming(str(today - timedelta(days=1)), str(end)) if g["date_utc"][:16] > now]


def backfill_left(store: Store):
    """Days of the look-back window not ingested yet (0 once the back-fill is complete)."""
    today = espn.today_et()
    start, stop = window_start(today), today - timedelta(days=SETTINGS.recheck_days)
    days = {str(start + timedelta(days=i)) for i in range(max(0, (stop - start).days))}
    return len(days - store.days_done("all"))


def analyze(store: Store, days_ahead=None, log=print):
    ctx = build_context(store)
    games = upcoming(store, days_ahead)
    log(f"[analyze] {ctx['n_games']:,} matches rated, {len(ctx['ratings']):,} clubs, {len(ctx['by_player']):,} players with line-up data")
    results = [analyze_game(store, g, ctx) for g in games]
    n_full = sum(1 for r in results if r["full"])
    left = backfill_left(store)
    if left:
        # Ratings built on part of the window pull every club toward average, which shows up as false
        # edges against favourites. No picks are logged (and open ones are dropped) until it is complete.
        dropped = store.conn.execute("DELETE FROM picks WHERE result IS NULL").rowcount
        store.commit()
        for r in results:
            r["picks"] = []
        log(f"[analyze] {len(results)} upcoming matches ({n_full} priced); still back-filling ({left} days left): no picks logged"
            + (f", {dropped} early picks dropped" if dropped else ""))
        return ctx, results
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
    log(f"[analyze] {len(results)} upcoming matches ({n_full} priced), {len(chosen)} picks on the board ({new} new)")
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
        closing = store.closing_quote(p["game_id"], p.get("book") or "polymarket", p["market_type"], p["outcome"], p["line"], p.get("player"))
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
