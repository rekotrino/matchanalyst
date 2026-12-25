"""End-to-end check of the football engine against the offline feeds: ingest, model sanity,
market matching, pick logging (once only), settlement and closing prices."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fake_feeds
from soccer_analyst import pipeline
from soccer_analyst.ingest import polymarket
from soccer_analyst.ingest.espn import player_minutes, today_et
from soccer_analyst.model import fit_to, p_btts, p_cover, p_total_over, summarize, total_from_over
from soccer_analyst.payload import build_payload
from soccer_analyst.scanner import settle
from soccer_analyst.storage import Store

pipeline.time.sleep = lambda s: None
quiet = lambda *a, **k: None


def test_model():
    S = summarize(1.6, 1.1)
    assert abs(S["p_home"] + S["p_draw"] + S["p_away"] - 1) < 1e-9
    assert S["p_home"] > S["p_away"] and 0.2 < S["p_draw"] < 0.32
    assert p_total_over(S, 0.5) > p_total_over(S, 2.5) > p_total_over(S, 4.5)
    assert abs(p_cover(S, True, -0.5) - S["p_home"]) < 1e-9 and abs(p_cover(S, False, 0.5) - (1 - S["p_home"])) < 1e-9
    assert 0.4 < p_btts(S) < 0.65
    lh, la = fit_to(0.20, 2.7)
    T = summarize(lh, la)
    assert abs((T["p_home"] - T["p_away"]) - 0.20) < 1e-3 and abs(lh + la - 2.7) < 1e-6
    assert abs(total_from_over(2.5, 0.5) - 2.67) < 0.05


def test_names_and_minutes():
    sim = polymarket.similarity
    assert sim("Aston Villa FC", "Aston Villa") == 1.0
    assert sim("1. FC Köln", "FC Cologne") == 1.0
    assert sim("FC Bayern München", "Bayern Munich") == 1.0
    assert sim("Manchester City FC", "Manchester United") <= 0.5
    assert sim("Newcastle United Jets FC", "Newcastle United") < 1.0 and sim("Barrow AFC", "Barnet") == 0.0
    assert polymarket.base_slug("epl-ast-lee-2026-12-26-more-markets") == "epl-ast-lee-2026-12-26"
    sub = [{"clock": {"displayValue": "59'"}, "substitution": True}]
    assert player_minutes({"starter": True, "subbedOut": False}) == 90
    assert player_minutes({"starter": True, "subbedOut": True, "plays": sub}) == 59
    assert player_minutes({"starter": False, "subbedIn": True, "plays": sub}) == 31
    assert player_minutes({"starter": False, "subbedIn": False}) == 0


def test_settle():
    base = {"home": "AVL", "away": "LEE"}
    S = lambda mt, side, line=None, h=2, a=1, row=None: settle(dict(base, market_type=mt, outcome=side, line=line), h, a, row)[0]
    assert S("moneyline", "AVL") == "win" and S("moneyline", "Draw") == "loss" and S("moneyline", "Draw", h=1, a=1) == "win"
    assert S("totals", "over", 2.5) == "win" and S("totals", "under", 2.5) == "loss" and S("totals", "over", 3.0) == "push"
    assert S("spreads", "AVL", -1.5) == "loss" and S("spreads", "LEE", 1.5) == "win"
    assert S("btts", "yes") == "win" and S("btts", "no", h=2, a=0) == "win"
    assert S("team_total", "AVL over", 1.5) == "win" and S("team_total", "LEE under", 0.5) == "loss"
    assert S("g", "over", 0.5, row={"min": 90, "g": 1}) == "win" and S("g", "over", 0.5, row=None) == "void"


def test_end_to_end():
    w = fake_feeds.World(today_et())
    fake_feeds.install(w)
    with tempfile.TemporaryDirectory() as d:
        st = Store(os.path.join(d, "s.sqlite"))
        pipeline.update(st, max_summaries=500, log=quiet)
        first = len(st.games_completed())
        assert pipeline.backfill_left(st) > 0
        pipeline.analyze(st, log=quiet)
        assert not st.pick_history()                         # nothing is logged on a half-loaded window
        for _ in range(3):                                   # older days are back-filled over the next runs
            pipeline.update(st, max_summaries=500, log=quiet)
        n_done = len(st.games_completed())
        assert 60 <= first < n_done and pipeline.backfill_left(st) == 0
        assert {g["league"] for g in st.games_completed()} == {"eng.1", "aus.1"}
        assert len(st.player_stats()) > 1000 and st.leagues_without_lineups() == {"aus.1"}

        ctx, results = pipeline.analyze(st, log=quiet)
        by_lg = {}
        for r in results:
            by_lg.setdefault(r["game"]["league"], []).append(r)
        assert len(by_lg["eng.1"]) == 10 and len(by_lg["aus.1"]) == 3 and all(r["full"] for r in results)
        # two clubs share the abbreviation NEW; the Jets must be paired with their own Polymarket match, not Newcastle United's
        keys = st.team_ids()
        jets = next(k for k, v in keys.items() if v == fake_feeds.TEAM_ID["Newcastle Jets"])
        utd = next(k for k, v in keys.items() if v == fake_feeds.TEAM_ID["Newcastle United"])
        assert {jets, utd} == {"NEW", "NEW-AUS"}
        for r in results:
            p, s = r["pred"], r["sim"]
            assert abs(p["p_home"] + p["p_draw"] + p["p_away"] - 1) < 1e-6 and 1.2 < p["exp_total"] < 5
            assert r["ref"]["source"] == "Polymarket" and len(r["lines_table"]) >= 15
            types = {m["market"]["market_type"] for m in r["markets"]}
            assert {"moneyline", "totals", "spreads", "both_teams_to_score", "soccer_team_totals"} <= types
            assert not any(t.startswith("first_half") or t == "soccer_exact_score" for t in types)
            assert abs(s["p_home"] + s["p_draw"] + s["p_away"] - 1) < 1e-9 and s["runs"] == 10000 and len(s["scores"]) >= 4
            assert s["sides"]["home"]["form"]["n"] == 10
            q = st.conn.execute("SELECT question FROM pm_latest WHERE game_id=? AND market_type='moneyline' AND sel='home'", (r["game"]["game_id"],)).fetchone()
            assert fake_feeds.PM_NAME.get(ctx["names"][r["game"]["home"]], ctx["names"][r["game"]["home"]] + " FC") in q[0]
            if r["game"]["league"] == "eng.1":
                assert r["prop_items"] and s["scorers"]["home"] and s["scorers"]["away"]
            else:                                             # no line-ups published: team model and simulation only
                assert not r["prop_items"] and not s["scorers"]["home"] and any("no line-up data" in n for n in s["notes"])
        # the simulation notices the sold striker and the injured player and trims those attacks
        sides = {x["team"]: x for r in results for x in r["sim"]["sides"].values()}
        liv, ars, che = sides["LIV"], sides["ARS"], sides["CHE"]
        assert liv["squad_factor"] < 1 and "not in the current squad" in liv["missing"][0]["note"]
        assert ars["squad_factor"] < 1 and ars["missing"][0]["note"] == "Out"
        assert che["squad_factor"] == 1 and not che["missing"]
        # ratings recover the generating strengths (correlation of estimated with true attack and defence)
        key_of = {v: k for k, v in keys.items()}

        def corr(x, y):
            mx, my = sum(x) / len(x), sum(y) / len(y)
            return sum((a - mx) * (b - my) for a, b in zip(x, y)) / (sum((a - mx) ** 2 for a in x) * sum((b - my) ** 2 for b in y)) ** 0.5
        est = [ctx["ratings"][key_of[fake_feeds.TEAM_ID[t]]] for t in fake_feeds.EPL]
        assert corr([w.strength[t][0] for t in fake_feeds.EPL], [e["att"] for e in est]) > 0.6
        assert corr([w.strength[t][1] for t in fake_feeds.EPL], [e["def"] for e in est]) > 0.6

        n_picks = len(st.pick_history())
        assert n_picks > 0
        # a second run adds no duplicate picks, re-fetches only the live window and no line-ups or squads again
        before = dict(w.calls)
        pipeline.update(st, max_summaries=500, log=quiet)
        pipeline.analyze(st, log=quiet)
        assert len(st.pick_history()) == n_picks
        assert w.calls["days"] - before["days"] <= 10 and w.calls["summaries"] == before["summaries"] and w.calls["rosters"] == before["rosters"]
        payload = build_payload(st)
        assert payload["sport"] == "soccer" and len(payload["games"]) == 13 and payload["n_priced"] == 13 and len(payload["leagues"]) == 2
        assert all(g["pred"]["p_draw"] > 0.1 and g["sim"]["scores"] for g in payload["games"])
        import json
        json.dumps(payload)
        light = build_payload.__globals__["analyze_game"](st, results[0]["game"], ctx, record=False, full=False)
        assert not light["markets"] and not light["picks"] and light["sim"]["runs"] == 10000
        # play the matches, ingest again, grade; prices stored before kick-off are the closing prices
        w.finished_extra = {m["id"] for m in w.matches.values() if not w.finished(m)}
        pipeline.update(st, max_summaries=500, log=quiet)
        assert pipeline.grade(st, log=quiet) == n_picks
        hist = st.pick_history()
        assert all(p["result"] in ("win", "loss", "push", "void") for p in hist)
        assert all(p["closing_price"] is not None for p in hist if p["result"] != "void")
        perf = pipeline.performance(st)
        assert perf["n"] + sum(1 for p in hist if p["result"] in ("push", "void")) == n_picks


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
