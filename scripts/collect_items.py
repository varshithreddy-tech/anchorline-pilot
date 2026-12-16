"""Fetch the last 24h of news locally (throwaway sqlite), run the headline filter, and save the judge's input items to JSON so before/after runs use identical data."""
import os, sys, json, pathlib
os.environ["DATABASE_URL"] = ""
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from storage.db import init_db, session
from core import engine, settings as st
from broker import alpaca_client as ac
from ai import qualify
init_db()
cal, clock, o, c = ac.today_session()
ctx = dict(day=clock.timestamp.astimezone(ac._et()).date().isoformat(), et_today=clock.timestamp.astimezone(ac._et()).date(),
           clock=clock, open_utc=o, close_utc=c, budget=engine.Budget(280), market_open=False, trading_day=True, force=True)
class Stop(Exception): pass
def grab(s, items, cfg):
    out = [{k: v for k, v in it.items() if k != "row"} for it in items]
    pathlib.Path(sys.argv[1]).write_text(json.dumps(out)); print("saved", len(out), "items"); raise Stop()
engine.MAX_JUDGE_ITEMS = 70
qualify.judge = grab
qualify.headline_filter = lambda s, items: list(range(len(items)))   # stress set: skip the filter so ~all items reach the judge
with session() as s:
    _, cur = st.current(s)
    try: engine.news_pipeline(s, ctx, cur, queue_only=True)
    except Stop: pass
