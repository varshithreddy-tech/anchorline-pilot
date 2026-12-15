"""Steps 4+5: fetch all sources, score last 24h of news, print decisions. DRY RUN: temp sqlite DB, no orders."""
import os, sys, pathlib
os.environ["DATABASE_URL"] = ""          # force local throwaway sqlite, never Neon
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from datetime import date
from sqlalchemy import select
from storage.db import init_db, session
from storage.models import Candidate
from core import engine, settings as st
from broker import alpaca_client as ac
init_db()
cal, clock, o, c = ac.today_session()
ctx = dict(day=clock.timestamp.astimezone(ac._et()).date().isoformat(), et_today=clock.timestamp.astimezone(ac._et()).date(),
           clock=clock, open_utc=o, close_utc=c, budget=engine.Budget(280), market_open=False, trading_day=True, force=True)
with session() as s:
    _, cur = st.current(s)
    stats = engine.news_pipeline(s, ctx, cur, queue_only=True)
    print(f"{'source':16}{'fetched':>8}{'w/ticker':>9}{'new':>5}  failures")
    for r in stats["sources"]:
        print(f"{r['source']:16}{r['fetched']:>8}{r['with_ticker']:>9}{r['new']:>5}  {r['failure'][:90]}")
    print("read", stats["read"], "candidates", stats["candidates"], "queued", stats["queued"], "errors", stats["errors"])
    print(f"\n{'ticker':7}{'event':20}{'mat':>4}{'trust':>6}{'fresh':>6}{'score':>6}  {'decision':22} reason")
    for cd in s.execute(select(Candidate).order_by(Candidate.score.desc())).scalars():
        f = cd.form or {}
        print(f"{cd.ticker:7}{(f.get('event_type') or '-')[:19]:20}{f.get('materiality','-'):>4}{cd.trust:>6.2f}{cd.freshness:>6}{cd.score:>6.2f}  {cd.decision:22} {(f.get('reason') or cd.detail)[:110]}")
    from sqlalchemy import func
    from storage.models import LLMCall
    print("LLM calls:", s.query(LLMCall).count(), "cost $", round(sum(x.cost for x in s.query(LLMCall)), 4))
