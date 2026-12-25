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
    assert polymarket.similarity("Aston Villa FC", "Aston Villa") == 1.0
    assert polymarket.similarity("1. FC Köln", "FC Cologne") == 1.0
    assert polymarket.similarity("FC Bayern München", "Bayern Munich") == 1.0
    assert polymarket.similarity("Manchester City FC", "Manchester United") < 1.0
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
        for _ in range(3):                                   # older days are back-filled over the next runs
            pipeline.update(st, max_summaries=500, log=quiet)
        n_done = len(st.games_completed())
        assert 60 <= first < n_done and n_done == sum(1 for m in w.matches.values() if w.finished(m))
        assert len(st.player_stats()) > 1000
        ctx, results = pipeline.analyze(st, log=quiet)
        assert len(results) == 10 and all(r["ref"]["source"] == "Polymarket" for r in results)
        for r in results:
            p = r["pred"]
            assert abs(p["p_home"] + p["p_draw"] + p["p_away"] - 1) < 1e-6 and 1.5 < p["exp_total"] < 4.5
            types = {m["market"]["market_type"] for m in r["markets"]}
            assert {"moneyline", "totals", "spreads", "both_teams_to_score", "soccer_team_totals"} <= types
            assert not any(t.startswith("first_half") or t == "soccer_exact_score" for t in types)
            assert len(r["lines_table"]) >= 15 and r["prop_items"]
        # ratings recover the generating strengths reasonably (rank correlation with true attack - defence)
        true = {fake_feeds.ABBR[t]: a - dd for t, (a, dd) in w.strength.items()}
        est = {t: v["att"] - v["def"] for t, v in ctx["ratings"].items()}
        ks = sorted(true)
        rank = lambda dct: {k: i for i, k in enumerate(sorted(ks, key=dct.get))}
        rt, re_ = rank(true), rank(est)
        n = len(ks)
        rho = 1 - 6 * sum((rt[k] - re_[k]) ** 2 for k in ks) / (n * (n * n - 1))
        assert rho > 0.6, rho
        n_picks = len(st.pick_history())
        assert n_picks > 0
        # a second run adds no duplicate picks and re-fetches only the live window
        before = w.calls["espn_days"]
        pipeline.update(st, max_summaries=500, log=quiet)
        assert w.calls["espn_days"] - before <= 7 * 8
        pipeline.analyze(st, log=quiet)
        assert len(st.pick_history()) == n_picks
        payload = build_payload(st)
        assert payload["sport"] == "soccer" and len(payload["games"]) == 10 and payload["teams"]
        assert all(g["pred"]["p_draw"] > 0.1 for g in payload["games"])
        import json
        json.dumps(payload)
        # play the matches, ingest again, grade
        w.finished_extra = {m["id"] for m in w.matches.values() if not w.finished(m)}
        st.conn.execute("DELETE FROM days_done")
        pipeline.update(st, max_summaries=500, log=quiet)
        assert pipeline.grade(st, log=quiet) == n_picks
        hist = st.pick_history()
        assert all(p["result"] in ("win", "loss", "push", "void") for p in hist)
        assert all(p["closing_price"] is not None for p in hist if p["result"] != "void"), [p["market_id"] for p in hist if p["closing_price"] is None]
        perf = pipeline.performance(st)
        assert perf["n"] + sum(1 for p in hist if p["result"] in ("push", "void")) == n_picks


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
