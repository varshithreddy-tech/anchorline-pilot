"""48h funnel per source + every positive item and the factor that kept it below the bar. Read-only (DB + Alpaca market data)."""
import sys, pathlib, collections, statistics
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from datetime import timedelta
from sqlalchemy import select
from storage.db import session
from storage.models import NewsItem, Candidate, Source, now
from core import settings as st
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import GetAssetsRequest
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from core.config import env

HOURS = int(sys.argv[1]) if len(sys.argv) > 1 else 48
with session() as s:
    _, cur = st.current(s)
    since = now() - timedelta(hours=HOURS)
    items = s.execute(select(NewsItem, Source.key).join(Source, Source.id == NewsItem.source_id).where(NewsItem.fetched_at >= since)).all()
    cands = s.execute(select(Candidate, NewsItem, Source).join(NewsItem, NewsItem.id == Candidate.news_item_id).join(Source, Source.id == NewsItem.source_id)
                      .where(Candidate.created_at >= since)).all()
bar = float(sys.argv[2]) if len(sys.argv) > 2 else cur["score_bar"]     # scores in the DB were computed under the OLD bar/freshness
tk = sorted({i.ticker for i, _ in items if i.ticker})
from broker import market_data as md
curnow = dict(cur, min_price=5.0, min_avg_volume=500_000)
bad = md.universe_check(tk, curnow)                     # FIXED gate: consolidated (SIP) volume
why_not = {t: f"{v[0]}: {v[1]}" for t, v in bad.items()}
tradable = {t: t not in bad for t in tk}
def group(k): return k if not k.startswith("web:") else "web:* (other outlets)"
f = collections.defaultdict(lambda: collections.Counter())
for i, k in items:
    g = group(k); f[g]["fetched"] += 1
    if i.ticker:
        f[g]["ticker"] += 1
        if tradable.get(i.ticker): f[g]["tradable"] += 1
seen = set()
for c, i, sr in cands:
    if i.id in seen: continue
    seen.add(i.id); g = group(sr.key)
    if c.form:
        f[g]["scored"] += 1
        fm = c.form
        if fm.get("direction") == "positive": f[g]["positive"] += 1
        if fm.get("direction") == "positive" and fm.get("is_new_information") and fm.get("is_fact_not_opinion") and c.score >= bar: f[g]["bar"] += 1
print(f"FUNNEL, last {HOURS}h (bar {bar}, min price {cur['min_price']}, min avg volume {cur['min_avg_volume']:,})")
print(f"{'source':26}{'fetched':>8}{'ticker':>8}{'tradable':>9}{'AI-scored':>10}{'positive':>9}{'passed bar':>11}")
tot = collections.Counter()
for g, c in sorted(f.items(), key=lambda x: -x[1]["fetched"]):
    print(f"{g:26}{c['fetched']:>8}{c['ticker']:>8}{c['tradable']:>9}{c['scored']:>10}{c['positive']:>9}{c['bar']:>11}"); tot.update(c)
print(f"{'TOTAL':26}{tot['fetched']:>8}{tot['ticker']:>8}{tot['tradable']:>9}{tot['scored']:>10}{tot['positive']:>9}{tot['bar']:>11}")
nt = collections.Counter(why_not[i.ticker].split(":")[0] for i, _ in items if i.ticker in why_not)
print("\nitems with a ticker but NOT tradable, by reason:", dict(nt))
print("\nPOSITIVE ITEMS (every one scored positive in the window)")
print(f"{'ticker':7}{'source':24}{'trust':>6}{'mat':>4}{'fresh':>6}{'score':>6}  {'tradable?':15} held back by")
rows = []
for c, i, sr in cands:
    fm = c.form or {}
    if fm.get("direction") != "positive": continue
    m, tr, fr = fm.get("materiality", 0), c.trust, c.freshness
    parts = {"materiality": m / 5, "trust": min(tr, 1.0), "freshness": fr}
    drag = [f"{k} {v:.2f}" for k, v in sorted(parts.items(), key=lambda x: x[1]) if v < 0.99]
    age_h = ((c.created_at - (i.published_at if i.published_at.tzinfo else i.published_at.replace(tzinfo=c.created_at.tzinfo))).total_seconds() / 3600)
    why = "passed bar" if c.score >= bar else ("; ".join(drag) + f" (news {age_h:.1f}h old at scoring)")
    rows.append((c.score, i.ticker, sr.key, tr, m, fr, c.decision, why, tradable.get(i.ticker), why_not.get(i.ticker, ""), i.url))
for sc, t, k, tr, m, fr, d, why, tdb, wn, url in sorted(rows, reverse=True):
    print(f"{t:7}{k[:23]:24}{tr:>6.2f}{m:>4}{fr:>6}{sc:>6.2f}  {'yes' if tdb else wn.split(':')[0][:14]:15} {d}: {why}")
print(len(rows), "positive items")
