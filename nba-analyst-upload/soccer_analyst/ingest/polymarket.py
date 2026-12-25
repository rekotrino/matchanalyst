"""Polymarket football events (gamma API, shapes verified 2026-12-24).

One match is a family of events sharing a base slug `{code}-{home}-{away}-{date}`:
  base                 3 Yes/No "moneyline" markets: home win / draw / away win (deep liquidity)
  -more-markets        totals 0.5..8.5, spreads, both_teams_to_score, soccer_team_totals, first-half markets
  -player-props        soccer_anytime_goalscorer, soccer_player_goals (2+ / 3+)   - usually unfunded placeholders
  -exact-score, -halftime-result, -first-to-score, -total-corners                - not priced here
Polymarket's 3-letter codes differ from ESPN's, so matches are paired by kick-off time and team names.
"""

import re
import unicodedata
from datetime import datetime, timezone

from nba_analyst.ingest.http import get_json
from nba_analyst.ingest.polymarket import BASE, _loads

SUFFIXES = ("-more-markets", "-player-props", "-exact-score", "-halftime-result", "-first-to-score", "-total-corners")
KEEP = {"moneyline", "totals", "spreads", "both_teams_to_score", "soccer_team_totals", "soccer_anytime_goalscorer", "soccer_player_goals"}
_STOP = {"fc", "afc", "cf", "sc", "ac", "as", "ss", "us", "cd", "ud", "rc", "rcd", "sk", "fk", "bv", "vfb", "vfl", "tsg", "sv", "club",
         "de", "calcio", "the", "balompie", "football", "futbol", "cp", "ca", "og", "ogc", "st", "saint"}
_ALIAS = {"koln": "cologne", "munchen": "munich", "internazionale": "inter", "wolves": "wolverhampton", "psg": "paris",
          "germain": "paris", "lisbon": "sporting", "monchengladbach": "gladbach", "hotspur": "tottenham", "spurs": "tottenham",
          "atletico": "atletico", "athletic": "athletic", "bilbao": "athletic", "milano": "milan"}
_SPREAD_RE = re.compile(r"Spread:\s*(.+?)\s*\(([-+]?\d+(?:\.\d+)?)\)")


def tokens(name):
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    out = set()
    for t in re.split(r"[^a-z]+", s):
        if len(t) < 2 or t in _STOP:
            continue
        out.add(_ALIAS.get(t, t))
    return out


def similarity(a, b):
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / min(len(ta), len(tb))


def base_slug(slug):
    for s in SUFFIXES:
        if slug.endswith(s):
            return slug[: -len(s)]
    return slug


def _kick(e):
    for k in ("startTime", "endDate"):
        v = e.get(k)
        if v:
            try:
                return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc)
            except ValueError:
                pass
    return None


def fetch_series(series_id, max_pages=6):
    """All open events of one competition, grouped by match: {base_slug: {title, kick, teams, markets[]}}."""
    groups, offset = {}, 0
    for _ in range(max_pages):
        page = get_json(f"{BASE}/events", {"series_id": series_id, "closed": "false", "active": "true", "limit": 100, "offset": offset})
        if not isinstance(page, list) or not page:
            break
        for e in page:
            slug = e.get("slug") or ""
            b = base_slug(slug)
            g = groups.setdefault(b, {"slug": b, "title": None, "kick": None, "teams": [], "markets": []})
            if slug == b:
                g["title"], g["kick"] = e.get("title"), _kick(e)
                g["teams"] = [t.get("name") for t in e.get("teams", []) or [] if t.get("name")]
            elif g["kick"] is None:
                g["kick"] = _kick(e)
            for m in e.get("markets", []) or []:
                mt = m.get("sportsMarketType")
                if mt not in KEEP or m.get("closed") or m.get("active") is False:
                    continue
                outcomes = _loads(m.get("outcomes"), [])
                try:
                    prices = [float(p) for p in _loads(m.get("outcomePrices"), [])]
                except (TypeError, ValueError):
                    continue
                if len(outcomes) != 2 or len(prices) != 2:
                    continue
                line = m.get("line")
                g["markets"].append({"market_id": str(m.get("id")), "question": m.get("question"), "group": m.get("groupItemTitle"),
                                     "market_type": mt, "line": float(line) if line is not None else None, "outcomes": outcomes,
                                     "prices": prices, "liquidity": float(m.get("liquidity") or 0.0), "bid_ask": float(m.get("spread") or 0.0)})
        if len(page) < 100:
            break
        offset += 100
    for g in groups.values():
        if len(g["teams"]) < 2 and g["title"] and " vs" in g["title"]:
            g["teams"] = [x.strip() for x in re.split(r"\s+vs\.?\s+", g["title"], maxsplit=1)]
    return groups


def match_game(group, games):
    """Pick the stored game this Polymarket match is. games: rows with date_utc, home_name, away_name."""
    if len(group["teams"]) < 2:
        return None
    a, b = group["teams"][0], group["teams"][1]
    best, best_score = None, 0.0
    for g in games:
        try:
            ko = datetime.strptime(g["date_utc"][:16], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if group["kick"] is not None and abs((ko - group["kick"]).total_seconds()) > 3 * 3600:
            continue
        straight = similarity(a, g["home_name"]) + similarity(b, g["away_name"])
        flipped = similarity(a, g["away_name"]) + similarity(b, g["home_name"])
        s = max(straight, flipped)
        if s > best_score:
            best, best_score = g, s
    # both sides recognisable, or one side exact with the kick-off time agreeing
    return best if best_score >= 1.5 or (best_score >= 1.0 and group["kick"] is not None) else None


def label_markets(group, game):
    """Add `sel` to each market: home / draw / away for 1X2, the team a spread or team total belongs to, the player for props."""
    hn, an = game["home_name"], game["away_name"]

    def side_of(text):
        sh, sa = similarity(text, hn), similarity(text, an)
        if max(sh, sa) < 0.5 or sh == sa:
            return None
        return "home" if sh > sa else "away"

    out = []
    for m in group["markets"]:
        mt, sel = m["market_type"], None
        q, grp = m.get("question") or "", m.get("group") or ""
        if mt == "moneyline":
            sel = "draw" if ("draw" in q.lower() or grp.lower().startswith("draw")) else side_of(grp or q)
        elif mt == "spreads":
            mm = _SPREAD_RE.search(q)
            sel = side_of(mm.group(1)) if mm else side_of(m["outcomes"][0])
            if mm and m["line"] is None:
                m["line"] = float(mm.group(2))
        elif mt == "soccer_team_totals":
            sel = side_of(re.sub(r"\s*O/U.*$", "", grp or q.split(":")[-1]))
        elif mt in ("soccer_anytime_goalscorer", "soccer_player_goals"):
            sel = q.split(":")[0].strip() or None
            if mt == "soccer_anytime_goalscorer":
                m["line"] = 0.5
        elif mt in ("totals", "both_teams_to_score"):
            sel = "-"
        if sel is None or (m["line"] is None and mt in ("totals", "spreads", "soccer_team_totals", "soccer_player_goals")):
            continue
        out.append(dict(m, sel=sel))
    return out
