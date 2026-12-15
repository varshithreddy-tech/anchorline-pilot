"""Step 6: place ONE small paper bracket order (KO, 5 sh) through the real order code and print it with its legs."""
import sys, pathlib, time
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from broker import alpaca_client as ac, market_data as md, orders
from core import rules, settings as st
from storage.db import init_db, session
from storage.models import Trade, Source
from news.sources import ensure_sources
init_db()
sym, qty = "KO", 5
atr, vol, last = md.atr_and_volume(sym)
price = md.latest_price(sym) or last
with session() as s:
    ensure_sources(s)
    _, cur = st.current(s)
    stop = rules.stop_price(price, atr, cur["stop_atr_mult"], cur["stop_min_pct"], cur["stop_max_pct"])
    target = rules.target_price(price, stop, cur["target_r"])
    op = orders.make_op_id(sym, "infrastructure-test", time.strftime("%Y-%m-%d"))
    t = s.query(Trade).filter(Trade.op_id == op).first()
    if not t:
        t = Trade(op_id=op, ticker=sym, status="QUEUED", shares=qty, plan_price=price, stop=stop, target=target, atr=atr,
                  queued_date=time.strftime("%Y-%m-%d"), score=0, news_url="https://www.sec.gov/",
                  reason="INFRASTRUCTURE TEST ORDER (build step 6): verifies bracket placement, legs and sync. Not a news-driven trade.",
                  breakdown=dict(test=True, size_pct=round(qty * price / 1000, 2)))
        s.add(t); s.flush()
    o, note = orders.place_bracket(t)
    t.buy_order_id, t.status, t.buy_date = str(o.id), "SUBMITTED", time.strftime("%Y-%m-%d")
    print("note:", note)
print("price", price, "ATR", round(atr, 2), "stop", stop, "target", target)
time.sleep(4)
o = ac.trading().get_order_by_id(o.id, filter=__import__("alpaca.trading.requests", fromlist=["GetOrderByIdRequest"]).GetOrderByIdRequest(nested=True))
v = lambda x: getattr(x, "value", x)
print(f"PARENT  id={o.id} {v(o.side)} {o.qty} {o.symbol} {v(o.order_type)} class={v(o.order_class)} tif={v(o.time_in_force)} status={v(o.status)} filled_avg={o.filled_avg_price}")
for leg in (o.legs or []):
    print(f"  LEG   id={leg.id} {v(leg.side)} {v(leg.order_type)} limit={leg.limit_price} stop={leg.stop_price} tif={v(leg.time_in_force)} status={v(leg.status)}")
