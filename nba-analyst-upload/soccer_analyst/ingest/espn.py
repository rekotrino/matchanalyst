"""ESPN public soccer API (shapes verified 2026-12-24 on eng.1 / esp.1 / ita.1 / ger.1 / uefa.*).

  {league}/scoreboard?dates=YYYYMMDD   one day only (date ranges answer 400)
      events[].competitions[0].competitors[]: homeAway, score, team{id, abbreviation, displayName},
          statistics[] (finished games: totalShots, shotsOnTarget, wonCorners, possessionPct, foulsCommitted)
      events[].competitions[0].odds[0]: DraftKings moneyline home/draw/away, total over/under, pointSpread
  {league}/summary?event=<id>
      rosters[].roster[]: starter, subbedIn, subbedOut, position.abbreviation, athlete{id, displayName},
          stats[] {name, value}, plays[] {clock.displayValue, substitution}
"""

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from nba_analyst.ingest.http import get_json

BASE = "https://site.api.espn.com/apis/site/v2/sports/soccer"
ET = ZoneInfo("America/New_York")
FULL_TIME = "STATUS_FULL_TIME"          # 90 minutes; AET / penalties carry other names and are not graded


def _et_date(iso_utc):
    return datetime.strptime(iso_utc[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=ZoneInfo("UTC")).astimezone(ET).strftime("%Y-%m-%d")


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _american(v):
    try:
        s = str(v).replace("+", "").strip()
        if s.upper() in ("EVEN", "EV"):
            return 100
        return int(float(s))
    except (TypeError, ValueError):
        return None


def _close(node, key="odds"):
    node = node or {}
    return (node.get("close") or node.get("open") or {}).get(key)


def parse_odds(o):
    """One ESPN odds block -> reference row (American prices), or None."""
    if not o:
        return None
    ml, tot, ps = o.get("moneyline") or {}, o.get("total") or {}, o.get("pointSpread") or {}
    row = {"provider": (o.get("provider") or {}).get("name", "?"),
           "ml_home": _american(_close(ml.get("home"))), "ml_draw": _american(_close(ml.get("draw"))),
           "ml_away": _american(_close(ml.get("away"))), "total": _float(o.get("overUnder")),
           "over_odds": _american(_close(tot.get("over"))), "under_odds": _american(_close(tot.get("under"))),
           "spread_home": _float(_close(ps.get("home"), "line"))}
    if row["ml_draw"] is None:
        row["ml_draw"] = _american((o.get("drawOdds") or {}).get("moneyLine"))
    return row if (row["ml_home"] is not None or row["total"] is not None) else None


def parse_events(events, league):
    """-> (games, team_stat_rows, reference_odds). Teams are raw {id, abbr, name}; the store assigns keys."""
    games, stats, ref = [], [], []
    for ev in events:
        comp = (ev.get("competitions") or [{}])[0]
        sides = {}
        for c in comp.get("competitors", []) or []:
            t = c.get("team") or {}
            sides[c.get("homeAway")] = {"id": str(t.get("id")), "abbr": t.get("abbreviation") or (t.get("shortDisplayName") or "?")[:3].upper(),
                                        "name": t.get("displayName") or t.get("name") or "?", "score": _int(c.get("score")),
                                        "stats": {s.get("name"): s.get("displayValue") for s in c.get("statistics", []) or []}}
        if "home" not in sides or "away" not in sides:
            continue
        st = (ev.get("status") or {}).get("type") or {}
        done = bool(st.get("completed"))
        g = {"game_id": str(ev["id"]), "league": league, "date_utc": ev["date"], "date_et": _et_date(ev["date"]),
             "season_year": (ev.get("season") or {}).get("year"), "home_team": sides["home"], "away_team": sides["away"],
             "home_score": sides["home"]["score"] if done else None, "away_score": sides["away"]["score"] if done else None,
             "completed": int(done), "status": st.get("name"), "finish": st.get("name") if done else None}
        games.append(g)
        if done:
            for ha in ("home", "away"):
                s = sides[ha]["stats"]
                if s:
                    stats.append({"game_id": g["game_id"], "side": ha, "shots": _int(s.get("totalShots")), "sot": _int(s.get("shotsOnTarget")),
                                  "corners": _int(s.get("wonCorners")), "possession": _float(s.get("possessionPct")),
                                  "fouls": _int(s.get("foulsCommitted"))})
        else:
            for o in comp.get("odds", []) or []:
                r = parse_odds(o)
                if r:
                    ref.append(dict(r, game_id=g["game_id"]))
                    break
    return games, stats, ref


def fetch_day(league, day):
    j = get_json(f"{BASE}/{league}/scoreboard", {"dates": f"{day:%Y%m%d}"})
    return parse_events(j.get("events", []) or [], league)


_CLOCK = re.compile(r"(\d+)'(?:\s*\+\s*(\d+))?")


def _minute(display):
    m = _CLOCK.search(display or "")
    return min(90, int(m.group(1))) if m else None


def player_minutes(p):
    """Minutes from the lineup flags and the substitution clock (stoppage time ignored)."""
    sub = next((_minute((x.get("clock") or {}).get("displayValue")) for x in p.get("plays", []) or [] if x.get("substitution")), None)
    if p.get("starter"):
        return (sub if sub is not None else 60) if p.get("subbedOut") else 90
    if p.get("subbedIn"):
        return max(1, 90 - (sub if sub is not None else 70))
    return 0


def pos_group(abbr):
    a = (abbr or "").upper()
    if a == "G":
        return "G"
    if a.startswith(("CD", "LB", "RB", "D", "SW", "WB", "LWB", "RWB")) or a in ("CB",):
        return "D"
    if a.startswith(("F", "S", "CF", "ST", "LF", "RF", "LW", "RW")):
        return "F"
    if a in ("SUB", ""):
        return None
    return "M"


def fetch_summary(league, game_id):
    """-> list of player rows for everyone who played."""
    j = get_json(f"{BASE}/{league}/summary", {"event": game_id})
    out = []
    for r in j.get("rosters", []) or []:
        ha = r.get("homeAway")
        for p in r.get("roster", []) or []:
            ath = p.get("athlete") or {}
            if not ath.get("id") or not (p.get("starter") or p.get("subbedIn")):
                continue
            s = {x.get("name"): x.get("value") for x in p.get("stats", []) or []}
            out.append({"game_id": str(game_id), "side": ha, "player_id": str(ath["id"]), "player": ath.get("displayName") or "?",
                        "position": pos_group((p.get("position") or {}).get("abbreviation")), "starter": int(bool(p.get("starter"))),
                        "min": player_minutes(p), "g": _int(s.get("totalGoals")) or 0, "a": _int(s.get("goalAssists")) or 0,
                        "sh": _int(s.get("totalShots")) or 0, "sot": _int(s.get("shotsOnTarget")) or 0,
                        "fouls": _int(s.get("foulsCommitted")) or 0, "yc": _int(s.get("yellowCards")) or 0,
                        "rc": _int(s.get("redCards")) or 0, "sv": _int(s.get("saves")) or 0})
    return out


def today_et():
    return datetime.now(ET).date()
