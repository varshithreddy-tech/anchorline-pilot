"""NO ORDERS. Re-score the last N hours of news under the NEW rules (session freshness, bar 2.5, materiality>=3, fixed volume gate)
and list what would have traded. Stored AI forms are reused; tradable items that never reached the AI are filtered + judged now."""
import sys, pathlib, collections
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from datetime import datetime, timedelta, timezone, date
from sqlalchemy import select
from storage.db import session
from storage.models import NewsItem, Candidate, Source, now
from core import settings as st, rules
from broker import alpaca_client as ac, market_data as md
from ai import qualify
from news import http

HOURS = int(sys.argv[1]) if len(sys.argv) > 1 else 48
UTC = timezone.utc
aw = lambda d: d if d.tzinfo else d.replace(tzinfo=UTC)
with session() as s:
    _, cur = st.current(s)
    since = now() - timedelta(hours=HOURS)
    rows = s.execute(select(NewsItem, Source).join(Source, Source.id == NewsItem.source_id)
                     .where(NewsItem.fetched_at >= since, NewsItem.ticker.is_not(None), NewsItem.status != "DUPLICATE")).all()
    stored = {}
    for c in s.execute(select(Candidate).where(Candidate.created_at >= since)).scalars():
        if c.form:
            stored[c.news_item_id] = c
    items = [(n, sr) for n, sr in rows]
print(f"settings: bar {cur['score_bar']}, tiers {cur['size_tiers']}, min materiality {cur['min_materiality']}, max {cur['max_new_trades_per_day']} new trades/day")
bad = md.universe_check(sorted({n.ticker for n, _ in items}), cur)
tradable = [(n, sr) for n, sr in items if n.ticker not in bad]
print(f"{len(items)} news items with a ticker in the last {HOURS}h -> {len(tradable)} pass the (fixed) tradability gate")

# calendar
today = datetime.now(UTC).date()
cal = {c.date: (ac._to_utc_et(c.open), ac._to_utc_et(c.close)) for c in ac.get_calendar(today - timedelta(days=14), today + timedelta(days=5))}
days = sorted(cal)
def prev_close(d):
    p = [x for x in days if x < d]
    return cal[max(p)][1] if p else cal[d][0] - timedelta(hours=17)
def slots(d):
    o, c = cal[d]
    out = [("preopen", o - timedelta(minutes=30)), ("open", o + timedelta(minutes=7))]
    t = o + timedelta(minutes=35)
    while t <= c - timedelta(minutes=30):
        out.append(("intraday", t)); t += timedelta(minutes=30)
    out.append(("close", c - timedelta(minutes=15)))
    return out
def next_slot(pub):
    for d in days:
        for kind, t in slots(d):
            if t >= pub + timedelta(minutes=2):
                return d, kind, t
    return None
def kind_of(t, d):
    o, c = cal[d]
    return "preopen" if t < o else "open" if t < o + timedelta(minutes=30) else "close" if t > c - timedelta(minutes=30) else "intraday"

# forms: stored, else AI now
need = [(n, sr) for n, sr in tradable if n.id not in stored]
print(f"{len([1 for n, _ in tradable if n.id in stored])} already AI-scored in the live run; {len(need)} never reached the AI (cap/filter/gate) -> filter + judge now")
forms = {}
if need:
    keep = qualify.headline_filter(None, [{"title": n.title, "ticker": n.ticker, "source": sr.key} for n, sr in need])
    short = [need[i] for i in keep][:60]
    print(f"headline filter kept {len(short)} of {len(need)}")
    its = [dict(title=n.title, summary=n.summary or "", text="", ticker=n.ticker, company=n.company or "", url=n.url,
                published_at=aw(n.published_at).isoformat(), source=sr.name) for n, sr in short]
    res = qualify.judge(None, its, cur)
    for i, (n, sr) in enumerate(short):
        f = res.get(i)
        if f is not None and not hasattr(f, "kind"):
            forms[n.id] = f.model_dump()
        else:
            print("   AI_ERROR", n.ticker, f)
for nid, c in stored.items():
    forms[nid] = c.form

# new-rule scoring
out, rejected = [], collections.Counter()
for n, sr in tradable:
    fm = forms.get(n.id)
    if not fm:
        continue
    pub = aw(n.published_at)
    if n.id in stored:
        t = aw(stored[n.id].created_at); d = max([x for x in days if cal[x][0] - timedelta(hours=2) <= t] or [days[0]])
        d = next((x for x in days if cal[x][1] + timedelta(hours=1) >= t), d); kind = kind_of(t, d)
    else:
        ns = next_slot(pub)
        if not ns: continue
        d, kind, t = ns
    o, c = cal[d]
    fr = rules.session_freshness(pub, t, prev_close(d), o, c, kind, cur["freshness_steps"], cur["freshness_late"], cur["freshness_overnight"])
    sc = rules.score(fm["materiality"], sr.trust, fr)
    why = None
    if fm["direction"] != "positive": why = "NOT_POSITIVE"
    elif not fm["is_new_information"]: why = "NOT_NEW_INFO"
    elif not fm["is_fact_not_opinion"]: why = "NOT_FACT"
    elif fm["violates_constraints"]: why = "FREE_TEXT_CONSTRAINT"
    elif fm["materiality"] < cur["min_materiality"]: why = "MATERIALITY_TOO_LOW"
    elif sc < cur["score_bar"]: why = "SCORE_BELOW_BAR"
    rejected[why or "PASS"] += 1
    if why is None:
        out.append(dict(day=d, kind=kind, t=t, n=n, sr=sr, fm=fm, fr=fr, sc=sc))
print("decisions under the new rules:", dict(rejected))

# price-move + link checks for the survivors, one trade per ticker, max trades/day
final, per_day, seen = [], collections.Counter(), set()
for x in sorted(out, key=lambda z: (z["day"], -z["sc"])):
    n, d, t = x["n"], x["day"], x["t"]
    note = ""
    if n.ticker in seen: note = "ALREADY_HELD (same ticker earlier)"
    elif per_day[d] >= cur["max_new_trades_per_day"]: note = "DAILY_CAP"
    else:
        ref = md.reference_price_for_news(n.ticker, aw(n.published_at))
        px = md.price_at(n.ticker, max(t, cal[d][0]))
        if ref and px and (px / ref - 1) * 100 > cur["max_move_since_news_pct"]:
            note = f"ALREADY_MOVED_5PCT (+{(px / ref - 1) * 100:.1f}%)"
        else:
            ok, why = http.link_opens(n.url)
            if not ok: note = f"LINK_NOT_OPEN ({why})"
    x["note"] = note
    if not note:
        seen.add(n.ticker); per_day[d] += 1
    final.append(x)
size = lambda sc: rules.size_pct_for_score(sc, cur["size_tiers"], cur["max_position_pct"])
print(f"\nWOULD TRADE under the new rules (no orders placed):  per day: {dict(per_day)}  total {sum(per_day.values())}")
print(f"{'day':11}{'run':9}{'ticker':7}{'size':>5}{'score':>6}  mat trust fresh  source / headline")
for x in final:
    n = x["n"]
    flag = f"   -> BLOCKED: {x['note']}" if x["note"] else ""
    print(f"{x['day']}  {x['kind']:8}{n.ticker:7}{size(x['sc']):>4.0f}%{x['sc']:>6.2f}   {x['fm']['materiality']}   {x['sr'].trust:.1f}  {x['fr']:.1f}   {x['sr'].key[:18]} | {n.title[:70]}{flag}")
    print(f"{'':50}reason: {x['fm']['reason'][:150]}\n{'':50}link: {n.url}")
