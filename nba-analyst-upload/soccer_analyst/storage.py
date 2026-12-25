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
CREATE TABLE IF NOT EXISTS pm_markets (
    game_id TEXT NOT NULL, event_slug TEXT NOT NULL, market_id TEXT NOT NULL, market_type TEXT NOT NULL, sel TEXT,
    line REAL, outcomes TEXT NOT NULL, prices TEXT NOT NULL, liquidity REAL, bid_ask REAL, question TEXT,
    fetched_at TEXT NOT NULL, PRIMARY KEY (market_id, fetched_at)
);
CREATE TABLE IF NOT EXISTS book_odds (
    game_id TEXT NOT NULL, book TEXT NOT NULL, market TEXT NOT NULL, side TEXT NOT NULL, line REAL, player TEXT, team TEXT,
    price REAL NOT NULL, liquidity REAL, note TEXT, fetched_at TEXT NOT NULL,
    PRIMARY KEY (game_id, book, market, side, line, player, fetched_at)
);
CREATE INDEX IF NOT EXISTS book_odds_game ON book_odds (game_id, fetched_at);
CREATE INDEX IF NOT EXISTS pm_markets_game ON pm_markets (game_id, fetched_at);
CREATE TABLE IF NOT EXISTS predictions (
    game_id TEXT NOT NULL, exp_home REAL, exp_away REAL, p_home REAL, p_draw REAL, p_away REAL, inputs TEXT,
    created_at TEXT NOT NULL, PRIMARY KEY (game_id, created_at)
);
CREATE TABLE IF NOT EXISTS picks (
    pick_id INTEGER PRIMARY KEY AUTOINCREMENT, game_id TEXT NOT NULL, market_id TEXT NOT NULL, market_type TEXT NOT NULL,
    line REAL, outcome TEXT NOT NULL, player TEXT, book TEXT, question TEXT, our_prob REAL NOT NULL, price REAL NOT NULL,
    edge REAL NOT NULL, stake REAL NOT NULL, mode TEXT NOT NULL DEFAULT 'paper', created_at TEXT NOT NULL,
    closing_price REAL, actual TEXT, result TEXT, pnl REAL, graded_at TEXT
);
"""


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
        """Stable display key for a club: its ESPN abbreviation, suffixed when two clubs share one (TOR, MON...)."""
        if team_id in self._keys:
            return self._keys[team_id]
        base = (abbr or name[:3]).upper()
        taken = set(self._keys.values())
        key, n = base, 2
        while key in taken:
            key, n = f"{base}{n}", n + 1
        self.conn.execute("INSERT INTO teams (team_id, key, abbr, name, league) VALUES (?,?,?,?,?)", (team_id, key, abbr, name, league))
        self._keys[team_id] = key
        return key

    def team_names(self):
        return {r["key"]: r["name"] for r in self.conn.execute("SELECT key, name FROM teams")}

    def team_leagues(self):
        """Domestic league of each club (the first non-UEFA league it was seen in)."""
        out = {}
        for r in self.conn.execute("SELECT home AS t, league FROM games UNION SELECT away AS t, league FROM games"):
            if not r["league"].startswith("uefa.") or r["t"] not in out:
                out[r["t"]] = r["league"]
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

    def games_missing_summary(self):
        return [dict(r) for r in self.conn.execute(
            "SELECT g.* FROM games g WHERE g.completed=1 AND NOT EXISTS (SELECT 1 FROM summaries_done s WHERE s.game_id=g.game_id) ORDER BY g.date_utc DESC")]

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

    def add_pm_markets(self, game_id, slug, markets):
        for m in markets:
            self._ins("pm_markets", {"game_id": game_id, "event_slug": slug, "market_id": m["market_id"], "market_type": m["market_type"],
                                     "sel": m.get("sel"), "line": m.get("line"), "outcomes": json.dumps(m["outcomes"]),
                                     "prices": json.dumps(m["prices"]), "liquidity": m.get("liquidity"), "bid_ask": m.get("bid_ask"),
                                     "question": m.get("question")})

    def latest_pm_markets(self, game_id):
        rows = [dict(r) for r in self.conn.execute("SELECT * FROM pm_markets WHERE game_id=? ORDER BY fetched_at DESC", (game_id,))]
        if not rows:
            return []
        # only the newest snapshot: a market missing from it has been closed or delisted
        newest = rows[0]["fetched_at"][:16]
        seen, out = set(), []
        for r in rows:
            if r["market_id"] in seen or r["fetched_at"][:16] < newest:
                continue
            seen.add(r["market_id"])
            r["outcomes"], r["prices"] = json.loads(r["outcomes"]), [float(p) for p in json.loads(r["prices"])]
            out.append(r)
        return out

    def add_quotes(self, quotes):
        ts = now_iso()
        for q in quotes:
            self.conn.execute("INSERT OR REPLACE INTO book_odds VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                              (q.game_id, q.book, q.market, q.side, q.line, q.player or "", q.team, q.price, q.liquidity, q.note, ts))

    def latest_quotes(self, game_id, exclude_book=None):
        rows = self.conn.execute("SELECT * FROM book_odds WHERE game_id=? ORDER BY fetched_at DESC", (game_id,)).fetchall()
        seen, out = set(), []
        for r in rows:
            k = (r["book"], r["market"], r["side"], r["line"], r["player"])
            if k in seen or r["book"] == exclude_book:
                continue
            seen.add(k)
            out.append(Quote(r["game_id"], r["book"], r["market"], r["side"], r["price"], line=r["line"], player=r["player"] or None,
                             team=r["team"], liquidity=r["liquidity"], note=r["note"], ts=r["fetched_at"]))
        return out

    def closing_quote(self, game_id, book, market, side, line, player, kickoff_utc):
        """Last stored price for that exact selection before kick-off (as implied probability), or None."""
        r = self.conn.execute(
            """SELECT price FROM book_odds WHERE game_id=? AND book=? AND market=? AND side=? AND player=?
               AND ((line IS NULL AND ? IS NULL) OR line=?) AND fetched_at<=? ORDER BY fetched_at DESC LIMIT 1""",
            (game_id, book, market, side, player or "", line, line, (kickoff_utc or "9999")[:16].replace("Z", "") + ":00+00:00")).fetchone()
        return (1.0 / r["price"]) if r and r["price"] else None

    def prune_odds(self, keep_days=21):
        cutoff = datetime.now(timezone.utc).timestamp() - keep_days * 86400
        iso = datetime.fromtimestamp(cutoff, timezone.utc).isoformat(timespec="seconds")
        for t in ("book_odds", "pm_markets"):
            self.conn.execute(f"DELETE FROM {t} WHERE fetched_at<? AND game_id IN (SELECT game_id FROM games WHERE completed=1)", (iso,))

    # -- predictions and picks -------------------------------------------------
    def add_prediction(self, game_id, pred, inputs):
        self.conn.execute("INSERT OR REPLACE INTO predictions VALUES (?,?,?,?,?,?,?,?)",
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
