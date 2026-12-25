"""SQLite store for the football engine. Every row is timestamped; odds keep their history
so closing prices can be read back when picks are graded."""

import json
import os
import sqlite3
from datetime import datetime, timezone

from nba_analyst.odds.base import Quote

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams (
    team_id TEXT PRIMARY KEY, key TEXT NOT NULL UNIQUE, abbr TEXT, name TEXT NOT NULL, league TEXT
);
CREATE TABLE IF NOT EXISTS games (
    game_id TEXT PRIMARY KEY, league TEXT NOT NULL, date_utc TEXT NOT NULL, date_et TEXT NOT NULL, season_year INTEGER,
    home TEXT NOT NULL, away TEXT NOT NULL, home_score INTEGER, away_score INTEGER,
    completed INTEGER NOT NULL DEFAULT 0, status TEXT, finish TEXT, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS team_game_stats (
    game_id TEXT NOT NULL, team TEXT NOT NULL, is_home INTEGER NOT NULL, shots INTEGER, sot INTEGER, corners INTEGER,
    possession REAL, fouls INTEGER, fetched_at TEXT NOT NULL, PRIMARY KEY (game_id, team)
);
CREATE TABLE IF NOT EXISTS player_game_stats (
    game_id TEXT NOT NULL, team TEXT NOT NULL, player_id TEXT NOT NULL, player TEXT NOT NULL, position TEXT,
    starter INTEGER, min INTEGER, g INTEGER, a INTEGER, sh INTEGER, sot INTEGER, fouls INTEGER, yc INTEGER, rc INTEGER, sv INTEGER,
    fetched_at TEXT NOT NULL, PRIMARY KEY (game_id, player_id)
);
CREATE TABLE IF NOT EXISTS summaries_done (game_id TEXT PRIMARY KEY, n_players INTEGER, fetched_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS days_done (league TEXT NOT NULL, day TEXT NOT NULL, PRIMARY KEY (league, day));
CREATE TABLE IF NOT EXISTS reference_odds (
    game_id TEXT NOT NULL, provider TEXT NOT NULL, ml_home INTEGER, ml_draw INTEGER, ml_away INTEGER, total REAL,
    over_odds INTEGER, under_odds INTEGER, spread_home REAL, fetched_at TEXT NOT NULL, PRIMARY KEY (game_id, provider, fetched_at)
);
CREATE TABLE IF NOT EXISTS leagues (league_id TEXT PRIMARY KEY, slug TEXT NOT NULL, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rosters (
    team_id TEXT NOT NULL, player_id TEXT NOT NULL, player TEXT NOT NULL, position TEXT, available INTEGER NOT NULL, note TEXT,
    fetched_at TEXT NOT NULL, PRIMARY KEY (team_id, player_id)
);
CREATE TABLE IF NOT EXISTS rosters_done (team_id TEXT PRIMARY KEY, n_players INTEGER, fetched_at TEXT NOT NULL);
-- Prices: only the newest snapshot is kept, and nothing is written after kick-off, so the stored row is the closing price.
CREATE TABLE IF NOT EXISTS pm_latest (
    market_id TEXT PRIMARY KEY, game_id TEXT NOT NULL, event_slug TEXT NOT NULL, market_type TEXT NOT NULL, sel TEXT,
    line REAL, outcomes TEXT NOT NULL, prices TEXT NOT NULL, liquidity REAL, bid_ask REAL, question TEXT, fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS pm_latest_game ON pm_latest (game_id);
CREATE TABLE IF NOT EXISTS odds_latest (
    game_id TEXT NOT NULL, book TEXT NOT NULL, market TEXT NOT NULL, side TEXT NOT NULL, line_key TEXT NOT NULL, player TEXT NOT NULL,
    line REAL, team TEXT, price REAL NOT NULL, liquidity REAL, note TEXT, fetched_at TEXT NOT NULL,
    PRIMARY KEY (game_id, book, market, side, line_key, player)
);
CREATE TABLE IF NOT EXISTS pred_latest (
    game_id TEXT PRIMARY KEY, exp_home REAL, exp_away REAL, p_home REAL, p_draw REAL, p_away REAL, inputs TEXT, created_at TEXT NOT NULL
);
DROP TABLE IF EXISTS pm_markets;
DROP TABLE IF EXISTS book_odds;
DROP TABLE IF EXISTS predictions;
CREATE INDEX IF NOT EXISTS games_date ON games (date_et);
CREATE INDEX IF NOT EXISTS games_home ON games (home, date_utc);
CREATE INDEX IF NOT EXISTS games_away ON games (away, date_utc);
CREATE INDEX IF NOT EXISTS pgs_player ON player_game_stats (player_id);
CREATE TABLE IF NOT EXISTS picks (
    pick_id INTEGER PRIMARY KEY AUTOINCREMENT, game_id TEXT NOT NULL, market_id TEXT NOT NULL, market_type TEXT NOT NULL,
    line REAL, outcome TEXT NOT NULL, player TEXT, book TEXT, question TEXT, our_prob REAL NOT NULL, price REAL NOT NULL,
    edge REAL NOT NULL, stake REAL NOT NULL, mode TEXT NOT NULL DEFAULT 'paper', created_at TEXT NOT NULL,
    closing_price REAL, actual TEXT, result TEXT, pnl REAL, graded_at TEXT
);
"""


def _line_key(line):
    return "" if line is None else f"{float(line):g}"


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._keys = {r["team_id"]: r["key"] for r in self.conn.execute("SELECT team_id, key FROM teams")}

    def _ins(self, table, row):
        cols = list(row) + ["fetched_at"]
        self.conn.execute(f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                          list(row.values()) + [now_iso()])

    def commit(self):
        self.conn.commit()

    # -- teams ---------------------------------------------------------------
    def team_key(self, team_id, abbr, name, league):
        """Stable display key for a club: its ESPN abbreviation; when another club already has it, the
        abbreviation plus the country of the competition (NEW-AUS), then a number."""
        if team_id in self._keys:
            return self._keys[team_id]
        base = (abbr or name[:3]).upper()
        taken = set(self._keys.values())
        key = base
        if key in taken:
            key = f"{base}-{(league or '').split('.')[0].upper()[:4]}"
        n = 2
        while key in taken:
            key, n = f"{base}{n}", n + 1
        self.conn.execute("INSERT INTO teams (team_id, key, abbr, name, league) VALUES (?,?,?,?,?)", (team_id, key, abbr, name, league))
        self._keys[team_id] = key
        return key

    def team_names(self):
        return {r["key"]: r["name"] for r in self.conn.execute("SELECT key, name FROM teams")}

    def team_ids(self):
        return {r["key"]: r["team_id"] for r in self.conn.execute("SELECT key, team_id FROM teams")}

    def team_leagues(self, since=None):
        """Main competition of each club: the one it has played most matches in (cups and Europe never win that count)."""
        cnt = {}
        q = "SELECT home, away, league FROM games" + (" WHERE date_et>=?" if since else "")
        for r in self.conn.execute(q, (since,) if since else ()):
            for t in (r["home"], r["away"]):
                d = cnt.setdefault(t, {})
                d[r["league"]] = d.get(r["league"], 0) + 1
        return {t: max(sorted(d), key=d.get) for t, d in cnt.items()}

    # -- leagues and squads ----------------------------------------------------
    def set_leagues(self, leagues):
        self.conn.executemany("INSERT OR REPLACE INTO leagues VALUES (?,?,?)", [(k, v[0], v[1]) for k, v in leagues.items()])

    def leagues(self):
        return {r["league_id"]: (r["slug"], r["name"]) for r in self.conn.execute("SELECT * FROM leagues")}

    def league_names(self):
        return {r["slug"]: r["name"] for r in self.conn.execute("SELECT slug, name FROM leagues")}

    def set_roster(self, team_id, rows):
        self.conn.execute("DELETE FROM rosters WHERE team_id=?", (team_id,))
        for r in rows:
            self._ins("rosters", {"team_id": team_id, "player_id": r["player_id"], "player": r["player"], "position": r["position"],
                                  "available": r["available"], "note": r["note"]})
        self._ins("rosters_done", {"team_id": team_id, "n_players": len(rows)})

    def roster_ages(self):
        return {r["team_id"]: r["fetched_at"] for r in self.conn.execute("SELECT team_id, fetched_at FROM rosters_done")}

    def rosters(self):
        out = {}
        for r in self.conn.execute("SELECT * FROM rosters"):
            out.setdefault(r["team_id"], {})[r["player_id"]] = dict(r)
        return out

    # -- games ---------------------------------------------------------------
    def upsert_game(self, g):
        h, a = g["home_team"], g["away_team"]
        row = {"game_id": g["game_id"], "league": g["league"], "date_utc": g["date_utc"], "date_et": g["date_et"],
               "season_year": g["season_year"], "home": self.team_key(h["id"], h["abbr"], h["name"], g["league"]),
               "away": self.team_key(a["id"], a["abbr"], a["name"], g["league"]), "home_score": g["home_score"],
               "away_score": g["away_score"], "completed": g["completed"], "status": g["status"], "finish": g["finish"]}
        self._ins("games", row)
        return row

    def game(self, game_id):
        r = self.conn.execute("SELECT * FROM games WHERE game_id=?", (game_id,)).fetchone()
        return dict(r) if r else None

    def upsert_team_stats(self, game_row, side, s):
        self._ins("team_game_stats", {"game_id": game_row["game_id"], "team": game_row[side], "is_home": int(side == "home"),
                                      "shots": s["shots"], "sot": s["sot"], "corners": s["corners"], "possession": s["possession"], "fouls": s["fouls"]})

    def upsert_player(self, r):
        self._ins("player_game_stats", r)

    def mark_summary(self, game_id, n):
        self._ins("summaries_done", {"game_id": game_id, "n_players": n})

    def mark_day(self, league, day):
        self.conn.execute("INSERT OR IGNORE INTO days_done VALUES (?,?)", (league, str(day)))

    def days_done(self, league):
        return {r[0] for r in self.conn.execute("SELECT day FROM days_done WHERE league=?", (league,))}

    def games_completed(self):
        return [dict(r) for r in self.conn.execute("SELECT * FROM games WHERE completed=1 ORDER BY date_utc")]

    def games_between(self, from_et, to_et, completed=None):
        q = "SELECT * FROM games WHERE date_et>=? AND date_et<=?" + ("" if completed is None else f" AND completed={int(completed)}") + " ORDER BY date_utc"
        return [dict(r) for r in self.conn.execute(q, (from_et, to_et))]

    def games_upcoming(self, from_et, to_et):
        return [g for g in self.games_between(from_et, to_et, completed=False) if (g.get("status") or "") not in ("STATUS_POSTPONED", "STATUS_CANCELED")]

    def last_games(self, team, n):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM games WHERE completed=1 AND (home=? OR away=?) ORDER BY date_utc DESC LIMIT ?", (team, team, n))]

    def summaries_done(self):
        return {r["game_id"]: r["n_players"] for r in self.conn.execute("SELECT game_id, n_players FROM summaries_done")}

    def leagues_without_lineups(self, min_tried=6):
        """Competitions where ESPN has returned no line-ups at all after several tries; their summaries are skipped."""
        rows = self.conn.execute("""SELECT g.league, COUNT(*) AS n, SUM(CASE WHEN s.n_players>0 THEN 1 ELSE 0 END) AS ok
                                    FROM summaries_done s JOIN games g ON g.game_id=s.game_id GROUP BY g.league""")
        return {r["league"] for r in rows if r["n"] >= min_tried and not r["ok"]}

    def prune_games(self, before_et):
        """Drop results older than the look-back window (and their stats), keeping graded-pick history intact."""
        ids = "SELECT game_id FROM games WHERE date_et<? AND game_id NOT IN (SELECT game_id FROM picks)"
        for tbl in ("team_game_stats", "player_game_stats", "summaries_done", "reference_odds", "pm_latest", "odds_latest", "pred_latest"):
            self.conn.execute(f"DELETE FROM {tbl} WHERE game_id IN ({ids})", (before_et,))
        self.conn.execute("DELETE FROM games WHERE date_et<? AND game_id NOT IN (SELECT game_id FROM picks)", (before_et,))

    def team_lines(self):
        """One row per team per finished 90-minute match, with the opponent's numbers alongside."""
        rows = self.conn.execute(
            """SELECT g.game_id, g.league, g.date_et, g.date_utc, g.home, g.away, g.home_score, g.away_score, g.finish,
                      h.shots AS h_shots, h.sot AS h_sot, h.corners AS h_corners, h.possession AS h_poss,
                      a.shots AS a_shots, a.sot AS a_sot, a.corners AS a_corners, a.possession AS a_poss
               FROM games g LEFT JOIN team_game_stats h ON h.game_id=g.game_id AND h.team=g.home
                            LEFT JOIN team_game_stats a ON a.game_id=g.game_id AND a.team=g.away
               WHERE g.completed=1 AND g.home_score IS NOT NULL AND g.away_score IS NOT NULL ORDER BY g.date_utc""")
        return [dict(r) for r in rows]

    def player_stats(self):
        return [dict(r) for r in self.conn.execute(
            """SELECT s.*, g.date_et, g.home, g.away, g.league FROM player_game_stats s JOIN games g ON g.game_id=s.game_id
               WHERE g.completed=1 ORDER BY g.date_utc""")]

    def game_player_stats(self, game_id):
        return [dict(r) for r in self.conn.execute("SELECT * FROM player_game_stats WHERE game_id=?", (game_id,))]

    # -- odds ----------------------------------------------------------------
    def add_reference_odds(self, r):
        self._ins("reference_odds", {k: r.get(k) for k in ("game_id", "provider", "ml_home", "ml_draw", "ml_away", "total", "over_odds", "under_odds", "spread_home")})

    def latest_reference_odds(self, game_id):
        r = self.conn.execute("SELECT * FROM reference_odds WHERE game_id=? ORDER BY fetched_at DESC LIMIT 1", (game_id,)).fetchone()
        return dict(r) if r else None

    def set_pm_markets(self, game_id, slug, markets):
        """Replace the stored snapshot for a match (a market missing from the new one has been closed or delisted)."""
        self.conn.execute("DELETE FROM pm_latest WHERE game_id=?", (game_id,))
        for m in markets:
            self._ins("pm_latest", {"market_id": m["market_id"], "game_id": game_id, "event_slug": slug, "market_type": m["market_type"],
                                    "sel": m.get("sel"), "line": m.get("line"), "outcomes": json.dumps(m["outcomes"]),
                                    "prices": json.dumps(m["prices"]), "liquidity": m.get("liquidity"), "bid_ask": m.get("bid_ask"),
                                    "question": m.get("question")})

    def latest_pm_markets(self, game_id):
        out = []
        for r in self.conn.execute("SELECT * FROM pm_latest WHERE game_id=?", (game_id,)):
            r = dict(r)
            r["outcomes"], r["prices"] = json.loads(r["outcomes"]), [float(p) for p in json.loads(r["prices"])]
            out.append(r)
        return out

    def games_with_markets(self):
        return {r[0] for r in self.conn.execute("SELECT DISTINCT game_id FROM pm_latest")}

    def set_quotes(self, game_id, book, quotes):
        ts = now_iso()
        self.conn.execute("DELETE FROM odds_latest WHERE game_id=? AND book=?", (game_id, book))
        self.conn.executemany("INSERT OR REPLACE INTO odds_latest VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                              [(q.game_id, q.book, q.market, q.side, _line_key(q.line), q.player or "", q.line, q.team, q.price,
                                q.liquidity, q.note, ts) for q in quotes])

    def latest_quotes(self, game_id, exclude_book=None):
        out = []
        for r in self.conn.execute("SELECT * FROM odds_latest WHERE game_id=?", (game_id,)):
            if r["book"] == exclude_book:
                continue
            out.append(Quote(r["game_id"], r["book"], r["market"], r["side"], r["price"], line=r["line"], player=r["player"] or None,
                             team=r["team"], liquidity=r["liquidity"], note=r["note"], ts=r["fetched_at"]))
        return out

    def closing_quote(self, game_id, book, market, side, line, player):
        """The last price stored for that exact selection (nothing is stored after kick-off), as implied probability."""
        r = self.conn.execute("SELECT price FROM odds_latest WHERE game_id=? AND book=? AND market=? AND side=? AND line_key=? AND player=?",
                              (game_id, book, market, side, _line_key(line), player or "")).fetchone()
        return (1.0 / r["price"]) if r and r["price"] else None

    def prune_reference(self):
        self.conn.execute("""DELETE FROM reference_odds WHERE fetched_at < (SELECT MAX(r2.fetched_at) FROM reference_odds r2
                             WHERE r2.game_id=reference_odds.game_id AND r2.provider=reference_odds.provider)""")

    # -- predictions and picks -------------------------------------------------
    def add_prediction(self, game_id, pred, inputs):
        self.conn.execute("INSERT OR REPLACE INTO pred_latest VALUES (?,?,?,?,?,?,?,?)",
                          (game_id, pred["exp_home"], pred["exp_away"], pred["p_home"], pred["p_draw"], pred["p_away"], json.dumps(inputs), now_iso()))

    def add_pick(self, p):
        self.conn.execute(
            """INSERT INTO picks (game_id,market_id,market_type,line,outcome,player,book,question,our_prob,price,edge,stake,mode,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (p["game_id"], p["market_id"], p["market_type"], p.get("line"), p["outcome"], p.get("player"), p.get("book"), p.get("question"),
             p["our_prob"], p["price"], p["edge"], p["stake"], p.get("mode", "paper"), now_iso()))

    def pick_keys(self):
        return {(r["game_id"], r["market_id"]) for r in self.conn.execute("SELECT game_id, market_id FROM picks")}

    def open_picks(self):
        return [dict(r) for r in self.conn.execute(
            """SELECT p.*, g.home, g.away, g.home_score, g.away_score, g.completed, g.finish, g.date_utc, g.status
               FROM picks p JOIN games g ON g.game_id=p.game_id WHERE p.result IS NULL""")]

    def grade_pick(self, pick_id, result, pnl, closing_price, actual):
        self.conn.execute("UPDATE picks SET result=?, pnl=?, closing_price=?, actual=?, graded_at=? WHERE pick_id=?",
                          (result, pnl, closing_price, actual, now_iso(), pick_id))

    def pick_history(self):
        return [dict(r) for r in self.conn.execute(
            """SELECT p.*, g.date_et, g.home, g.away, g.league FROM picks p JOIN games g ON g.game_id=p.game_id ORDER BY p.created_at""")]
