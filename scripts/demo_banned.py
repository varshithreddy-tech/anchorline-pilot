"""Local dry run (sqlite, no orders): ban Healthcare+Energy, run the real pipeline on the last 24h, show decisions."""
import os, sys, pathlib, collections
os.environ["DATABASE_URL"] = ""
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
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
    st.apply(s, {"banned_sectors": ["Healthcare", "Energy"], "banned_tickers": ["TSLA"]}, source="demo", note="demo ban")
    _, cur = st.current(s)
    stats = engine.news_pipeline(s, ctx, cur, queue_only=True)
    rows = s.execute(select(Candidate)).scalars().all()
    print("decisions:", dict(collections.Counter(r.decision for r in rows)))
    for r in [r for r in rows if r.decision in ("BANNED_SECTOR", "BANNED_TICKER")][:8]:
        print(f"  {r.ticker:6} {r.decision:14} {r.detail[:120]}")
    print("errors:", stats["errors"][:3])
