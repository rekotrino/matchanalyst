"""Turn Polymarket football markets into Quote rows, price every selection from the
score matrix, and size paper picks. One selection = one (market, side, line, player)."""

from nba_analyst.odds.base import Quote, best_quote

from .config import SETTINGS
from .model import p_btts, p_cover, p_team_over, p_total_over

DRAW = "Draw"
PROP_STATS = {"g", "a", "sh", "sot"}
MARKET_LABEL = {"moneyline": "1X2", "totals": "Total goals", "spreads": "Handicap", "btts": "Both teams to score",
                "team_total": "Team goals", "g": "Goals", "a": "Assists", "sh": "Shots", "sot": "Shots on target"}


def _yes_no(m):
    """(index of the Yes/Over outcome, index of the No/Under outcome)."""
    o0 = str(m["outcomes"][0]).lower()
    return (0, 1) if o0 in ("yes", "over") else (1, 0)


def pm_selections(game, m):
    """One stored Polymarket market -> [(market, side, line, player, team, outcome_index)]."""
    home, away, mt, sel, line = game["home"], game["away"], m["market_type"], m.get("sel"), m.get("line")
    yi, ni = _yes_no(m)
    if mt == "moneyline":
        side = {"home": home, "away": away, "draw": DRAW}.get(sel)
        return [("moneyline", side, None, None, None, yi)] if side else []     # the No side ("not this result") is not scanned
    if mt == "totals":
        return [("totals", "over", line, None, None, yi), ("totals", "under", line, None, None, ni)]
    if mt == "spreads" and sel in ("home", "away"):
        t, o = (home, away) if sel == "home" else (away, home)
        return [("spreads", t, line, None, t, 0), ("spreads", o, -line, None, o, 1)]   # outcomes[0] is the team named in the question
    if mt == "both_teams_to_score":
        return [("btts", "yes", None, None, None, yi), ("btts", "no", None, None, None, ni)]
    if mt == "soccer_team_totals" and sel in ("home", "away"):
        t = home if sel == "home" else away
        return [("team_total", f"{t} over", line, None, t, yi), ("team_total", f"{t} under", line, None, t, ni)]
    if mt in ("soccer_anytime_goalscorer", "soccer_player_goals") and sel:
        return [("g", "over", line, sel, None, yi), ("g", "under", line, sel, None, ni)]
    return []


def pm_quotes(game, markets):
    out = []
    for m in markets:
        half = (m.get("bid_ask") or 0.0) / 2
        for market, side, line, player, team, idx in pm_selections(game, m):
            ask = min(0.999, m["prices"][idx] + half)
            if ask <= 0.001:
                continue
            out.append(Quote(game["game_id"], "polymarket", market, side, 1 / ask, line=line, player=player, team=team,
                             liquidity=m.get("liquidity") or 0.0, ts=m.get("fetched_at")))
    return out


def make_prob_fn(game, S, fns):
    home, away = game["home"], game["away"]

    def prob(q):
        if q.market == "moneyline":
            return {home: S["p_home"], away: S["p_away"], DRAW: S["p_draw"]}.get(q.side)
        if q.market == "totals" and q.line is not None:
            po = p_total_over(S, q.line)
            return po if q.side == "over" else 1 - po
        if q.market == "spreads" and q.line is not None and q.side in (home, away):
            return p_cover(S, q.side == home, q.line)
        if q.market == "btts":
            b = p_btts(S)
            return b if q.side == "yes" else 1 - b
        if q.market == "team_total" and q.line is not None:
            team, _, ou = q.side.rpartition(" ")
            if team not in (home, away):
                return None
            po = p_team_over(S, team == home, q.line)
            return po if ou == "over" else 1 - po
        if q.market in PROP_STATS and q.player and q.line is not None:
            n = q.player.lower()
            key = (n, q.market) if (n, q.market) in fns else None
            if key is None:
                c = [k for k in fns if k[1] == q.market and k[0].split()[-1] == n.split()[-1]]
                key = c[0] if len(c) == 1 else None
            if key:
                po = fns[key]["p_fn"](q.line)
                return po if q.side == "over" else 1 - po
        return None
    return prob


def price_markets(game, markets, prob):
    """Rows for the "Polymarket scan" table: every stored market with our probability beside the price."""
    priced = []
    for m in markets:
        half = (m.get("bid_ask") or 0.0) / 2
        rows = []
        for market, side, line, player, team, idx in pm_selections(game, m):
            q = Quote(game["game_id"], "polymarket", market, side, 2.0, line=line, player=player, team=team)
            p = prob(q)
            if p is None:
                continue
            mid = m["prices"][idx]
            buy = min(0.999, mid + half)
            rows.append({"outcome": str(m["outcomes"][idx]) if market != "moneyline" else side, "our_prob": p, "price": mid,
                         "buy_price": buy, "edge": p - buy})
        priced.append({"market": m, "rows": rows or None})
    return priced


def lines_table(game, quotes, prob):
    groups = {}
    for q in quotes:
        if q.market in PROP_STATS:
            continue
        groups.setdefault((q.market, q.side, q.line), []).append(q)
    rows = []
    for (market, side, line), qs in groups.items():
        p = prob(qs[0])
        b = best_quote(qs)
        if p is None or b is None:
            continue
        rows.append({"market": MARKET_LABEL.get(market, market), "side": side, "line": line, "our_prob": round(p, 3),
                     "best_price": round(b.price, 3), "best_book": b.book, "edge": round(p - 1 / b.price, 3),
                     "quoted_at": max((q.ts for q in qs if q.ts), default=None),
                     "books": {q.book: round(q.price, 3) for q in sorted(qs, key=lambda x: -x.price)},
                     "liquidity": next((q.liquidity for q in qs if q.book == "polymarket"), None)})
    order = {"1X2": 0, "Total goals": 1, "Both teams to score": 2, "Handicap": 3, "Team goals": 4}
    rows.sort(key=lambda r: (order.get(r["market"], 9), r["line"] if r["line"] is not None else 0, r["side"]))
    return rows


def kelly_stake(p, buy, cfg=None):
    cfg = cfg or SETTINGS.betting
    b = (1 - buy) / buy
    f = max(0.0, (p * b - (1 - p)) / b) * cfg.kelly_fraction if b > 0 else 0.0
    return round(min(f, cfg.max_stake_pct) * cfg.bankroll, 2)


def scan(game, quotes, prob, cfg=None):
    """Paper-pick candidates: best price per selection, liquid, edge and probability above the floors;
    at most one result market (1X2 / handicap), one goals market (total / BTTS / team goals) and one bet per player."""
    cfg = cfg or SETTINGS.betting
    groups = {}
    for q in quotes:
        groups.setdefault((q.market, q.side, q.line, (q.player or "").lower()), []).append(q)
    cands = []
    for qs in groups.values():
        qs = [q for q in qs if q.book != "polymarket" or (q.liquidity or 0) >= cfg.min_liquidity]
        b = best_quote(qs)
        if b is None:
            continue
        p = prob(b)
        if p is None:
            continue
        buy = 1 / b.price
        edge = p - buy
        if edge < cfg.edge_threshold or p < cfg.prob_floor:
            continue
        line = "" if b.line is None else f" {b.line:+g}" if b.market == "spreads" else f" {b.line:g}"
        label = f"{b.player}: {MARKET_LABEL.get(b.market, b.market)} {b.side}{line}" if b.player else f"{MARKET_LABEL.get(b.market, b.market)}: {b.side}{line}"
        cands.append({"game_id": game["game_id"], "matchup": f"{game['away']} @ {game['home']}",
                      "market_id": f"{b.book}:{b.market}:{b.side}:{b.line}:{(b.player or '').lower()}", "market_type": b.market,
                      "line": b.line, "question": label, "outcome": b.side, "player": b.player, "book": b.book, "our_prob": p,
                      "price": buy, "buy_price": buy, "decimal": b.price, "edge": edge, "liquidity": b.liquidity,
                      "stake": kelly_stake(p, buy, cfg), "books": {q.book: round(q.price, 3) for q in qs}})
    cands.sort(key=lambda c: (-c["edge"], -c["our_prob"]))
    picks, used = [], set()
    for c in cands:
        if len(picks) >= cfg.max_picks_per_game:
            break
        slot = "result" if c["market_type"] in ("moneyline", "spreads") else ("goals" if c["market_type"] in ("totals", "btts", "team_total") else "p:" + (c["player"] or "").lower())
        if slot in used or c["stake"] <= 0:
            continue
        used.add(slot)
        picks.append(c)
    return cands, picks


def select_daily(picks, cfg=None):
    cfg = cfg or SETTINGS.betting
    return sorted(picks, key=lambda c: (-c["edge"], -c["our_prob"]))[:cfg.max_picks_per_day]


def settle(pick, home_score, away_score, player_row=None):
    """-> ('win' | 'loss' | 'push' | 'void', actual). Scores are the 90-minute result."""
    mt, side, line = pick["market_type"], pick["outcome"], pick["line"]
    home, away = pick["home"], pick["away"]
    hs, as_ = home_score, away_score
    if mt == "moneyline":
        actual = home if hs > as_ else (away if as_ > hs else DRAW)
        return ("win" if side == actual else "loss"), f"{hs}-{as_}"
    if mt == "totals":
        t = hs + as_
        return ("push" if t == line else "win" if (t > line) == (side == "over") else "loss"), str(t)
    if mt == "spreads":
        m = ((hs - as_) if side == home else (as_ - hs)) + line
        return ("push" if m == 0 else "win" if m > 0 else "loss"), f"{hs}-{as_}"
    if mt == "btts":
        both = hs > 0 and as_ > 0
        return ("win" if both == (side == "yes") else "loss"), f"{hs}-{as_}"
    if mt == "team_total":
        team, _, ou = side.rpartition(" ")
        v = hs if team == home else as_
        return ("push" if v == line else "win" if (v > line) == (ou == "over") else "loss"), str(v)
    if mt in PROP_STATS:
        if not player_row or not player_row.get("min"):
            return "void", None
        v = player_row.get(mt) or 0
        return ("push" if v == line else "win" if (v > line) == (side == "over") else "loss"), str(v)
    return "void", None
