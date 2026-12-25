"""  python -m soccer_analyst run            ingest + grade + analyse (the scheduled command)
     python -m soccer_analyst update | analyze | grade
     python -m soccer_analyst export-site site   index.html + data.json + version.json for a static host
     python -m soccer_analyst serve          local board at http://127.0.0.1:8770
"""
import argparse
import json
import os
import sys

from . import pipeline
from .config import LEAGUES, SETTINGS
from .payload import build_payload
from .storage import Store


def main(argv=None):
    ap = argparse.ArgumentParser(prog="soccer_analyst")
    ap.add_argument("--db", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for n in ("run", "update"):
        s = sub.add_parser(n)
        s.add_argument("--max-summaries", type=int, default=150)
        s.add_argument("--leagues", default=None, help="comma-separated ESPN codes (default: all in config.LEAGUES)")
        s.add_argument("--days", type=int, default=None)
    sub.add_parser("analyze").add_argument("--days", type=int, default=None)
    sub.add_parser("grade")
    s = sub.add_parser("export-site")
    s.add_argument("out", nargs="?", default="site")
    s.add_argument("--days", type=int, default=None)
    s.add_argument("--embed", action="store_true", help="single index.html with the data inside")
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=8770)
    a = ap.parse_args(argv)
    db = a.db or SETTINGS.db_path
    if a.cmd in ("run", "update"):
        leagues = [x.strip() for x in a.leagues.split(",")] if a.leagues else None
        bad = [x for x in (leagues or []) if x not in LEAGUES]
        if bad:
            sys.exit(f"unknown league code(s): {', '.join(bad)}; known: {', '.join(LEAGUES)}")
        pipeline.update(Store(db), max_summaries=a.max_summaries, leagues=leagues)
    if a.cmd in ("run", "analyze", "grade"):
        st = Store(db)
        pipeline.grade(st)
        if a.cmd != "grade":
            pipeline.analyze(st, days_ahead=a.days)
        print("[record]", pipeline.performance(st))
    if a.cmd == "export-site":
        from nba_analyst.web import page_html
        if not os.path.exists(db):
            sys.exit(f"[site] no database at {db}; run `python -m soccer_analyst run` first")
        data = build_payload(Store(db), a.days)
        os.makedirs(a.out, exist_ok=True)
        path = os.path.join(a.out, "index.html")
        with open(path, "w", encoding="utf-8") as f:
            f.write(page_html(data if a.embed else None))
        if not a.embed:
            with open(os.path.join(a.out, "data.json"), "w", encoding="utf-8") as f:
                json.dump(data, f)
            with open(os.path.join(a.out, "version.json"), "w", encoding="utf-8") as f:
                json.dump({"stamp": data["generated_at"], "sports": ["soccer"]}, f)
        print(f"[site] {path}: {len(data['games'])} matches, {len(data['teams'])} clubs")
    if a.cmd == "serve":
        from nba_analyst.web import serve
        serve(db, port=a.port, builder=build_payload, store_cls=Store, label="Soccer")


if __name__ == "__main__":
    sys.exit(main())
