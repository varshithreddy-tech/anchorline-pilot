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

# forms: EVERY tradable item is judged now with the current prompt (no headline filter, no cap)
from concurrent.futures import ThreadPoolExecutor
from news import edgar
alp_trust = None
with session() as s:
    alp_trust = s.execute(select(Source).where(Source.key == "alpaca_news")).scalar_one().trust
from news import links, sectors, fundamentals
def eff_trust(sr):                                     # known publishers via Alpaca News 0.7; unknown domains 0.3
    if sr.key.startswith("web:"):
        return alp_trust if links.is_known_publisher(sr.key[4:]) else 0.3
    return sr.trust
shell = {}
with session() as s3:
    for tk in sorted({n.ticker for n, _ in tradable}):
        try: shell[tk] = str(sectors.lookup(s3, tk).get("sic") or "") == "6770"
        except Exception: shell[tk] = False
    mcap = {tk: fundamentals.market_cap(s3, tk, md.LAST_CLOSE.get(tk)) for tk in sorted({n.ticker for n, _ in tradable})}
n_shell = sum(1 for n, _ in tradable if shell.get(n.ticker))
tradable = [(n, sr) for n, sr in tradable if not shell.get(n.ticker)]
print(f"SHELL_COMPANY rejected before the AI: {n_shell} items; market cap known for {sum(1 for v in mcap.values() if v)} of {len(mcap)} tickers")
pre_rejected = collections.Counter(); pre = {}
cand_items = []
print(f"opening SEC filing pages for {sum(1 for n, sr in tradable if sr.key == 'sec_8k')} 8-Ks ...")
for n, sr in tradable:
    text, fitems = "", []
    if sr.key == "sec_8k":
        try:
            fitems, text = edgar.fetch_detail(n.url)
        except Exception:
            pass
        if fitems and not edgar.relevant(fitems):
            pre[n.id] = "NOT_NEW_INFO(8-K items not market-moving)"; pre_rejected["8K_ITEMS_NOT_MARKET_MOVING"] += 1
            continue
    hint = edgar.item_hint(fitems)
    cand_items.append((n, sr, dict(title=n.title, summary=(("8-K items: " + ", ".join(fitems) + (f" ({hint})" if hint else "") + ". ") if fitems else "") + (n.summary or ""),
                text=text, ticker=n.ticker, company=n.company or "", url=n.url, published_at=aw(n.published_at).isoformat(), source=sr.name, market_cap=mcap.get(n.ticker))))
print(f"{len(cand_items)} items go to the AI ({dict(pre_rejected)} rejected before it); judging in batches of 3 ...")
chunks = [cand_items[k:k + 6] for k in range(0, len(cand_items), 6)]
def run(ch):
    try:
        return qualify.judge(None, [x[2] for x in ch], cur)
    except Exception as e:
        return {i: qualify.AIFailure("exc", str(e)) for i in range(len(ch))}
with ThreadPoolExecutor(3) as ex:
    outs = list(ex.map(run, chunks))
forms = {}; ai_err = 0
for ch, res in zip(chunks, outs):
    for i, (n, sr, _) in enumerate(ch):
        f = res.get(i)
        if f is not None and not hasattr(f, "kind"):
            forms[n.id] = f.model_dump()
        else:
            ai_err += 1
print(f"AI forms: {len(forms)} ok, {ai_err} AI_ERROR; judge calls ~{(len(cand_items) + 2) // 3}")
stored = {}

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
    tr = eff_trust(sr)
    mat = fm["materiality"]
    if fm.get("contract_value_usd") and mcap.get(n.ticker) and fm["contract_value_usd"] < 0.02 * mcap[n.ticker]:
        mat = min(mat, 2)
    sc = rules.score(mat, tr, fr)
    why = None
    if fm["direction"] != "positive": why = "NOT_POSITIVE"
    elif not fm["is_new_information"] or (fm.get("previously_announced") and not fm.get("terms_changed")): why = "NOT_NEW_INFO"
    elif not fm["is_fact_not_opinion"]: why = "NOT_FACT"
    elif fm["violates_constraints"]: why = "FREE_TEXT_CONSTRAINT"
    elif mat < cur["min_materiality"]: why = "MATERIALITY_TOO_LOW"
    elif sc < cur["score_bar"]: why = "SCORE_BELOW_BAR"
    rejected[why or "PASS"] += 1
    if why is None:
        out.append(dict(day=d, kind=kind, t=t, n=n, sr=sr, fm=fm, fr=fr, sc=sc, tr=tr))
print("decisions under the new rules:", dict(rejected), "| rejected before AI:", dict(pre_rejected))

# price-move + link checks for the survivors, one trade per ticker, max trades/day
final, per_day, seen = [], collections.Counter(), set()
for x in sorted(out, key=lambda z: (z["day"], -z["sc"])):
    n, d, t = x["n"], x["day"], x["t"]
    note = ""
    if n.ticker in seen: note = "ALREADY_HELD (same ticker earlier)"
    elif per_day[d] >= cur["max_new_trades_per_day"]: note = "DAILY_CAP"
    else:
        ref = md.reference_price_for_news(n.ticker, aw(n.published_at))
        oka, whya = links.article_check(n.url)
        px = md.price_at(n.ticker, max(t, cal[d][0]))
        fmx = x["fm"]
        atr_, _, lc = md.atr_and_volume(n.ticker, 14)
        if fmx.get("is_takeover_target") and not (fmx.get("offer_price_per_share") or 0) > 0:
            note = "CAPPED_BY_OFFER (target of an offer, per-share price not stated: upside cannot be shown)"
        elif fmx.get("is_takeover_target") and px and atr_:
            stp = rules.stop_price(px, atr_, cur["stop_atr_mult"], cur["stop_min_pct"], cur["stop_max_pct"])
            okc, up, need = rules.offer_cap_check(px, stp, fmx.get("offer_price_per_share") or 0, cur["target_r"])
            if not okc: note = f"CAPPED_BY_OFFER (offer {fmx.get('offer_price_per_share')} - price {px:.2f} = {up:.2f} < {need:.2f})"
        if not oka: note = f"LINK_NOT_ARTICLE ({whya})"
        if note: pass
        elif ref and px and (px / ref - 1) * 100 > cur["max_move_since_news_pct"]:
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
    print(f"{x['day']}  {x['kind']:8}{n.ticker:7}{size(x['sc']):>4.0f}%{x['sc']:>6.2f}   {x['fm']['materiality']}   {x['tr']:.1f}  {x['fr']:.1f}   {x['sr'].key[:18]} | {n.title[:70]}{flag}")
    print(f"{'':50}reason: {x['fm']['reason'][:150]}\n{'':50}link: {n.url}")


# ------------------------------------------------------------------ funnel under the new pipeline, per source
from sqlalchemy import func
grp = lambda k: "alpaca_news (all outlets)" if (k.startswith("web:") or k == "alpaca_news") else k
with session() as s2:
    tot = collections.Counter()
    for k, c in s2.execute(select(Source.key, func.count(NewsItem.id)).join(NewsItem, NewsItem.source_id == Source.id)
                           .where(NewsItem.fetched_at >= since, NewsItem.status != "DUPLICATE").group_by(Source.key)):
        tot[grp(k)] += c
F = collections.defaultdict(collections.Counter)
for g, c in tot.items(): F[g]["fetched"] = c
for n, sr in items: F[grp(sr.key)]["ticker"] += 1
for n, sr in tradable: F[grp(sr.key)]["tradable"] += 1
for n, sr, _ in cand_items: F[grp(sr.key)]["ai_scored"] += 1
pos = {x["n"].id for x in out}
for n, sr, _ in cand_items:
    fm = forms.get(n.id)
    if fm and fm["direction"] == "positive": F[grp(sr.key)]["positive"] += 1
for x in out: F[grp(x["sr"].key)]["passed_bar"] += 1
for x in final:
    if not x["note"]: F[grp(x["sr"].key)]["would_trade"] += 1
cols = ["fetched", "ticker", "tradable", "ai_scored", "positive", "passed_bar", "would_trade"]
print("\nFUNNEL (new pipeline, last %dh): " % HOURS + "  ".join(f"{c:>10}" for c in cols))
tt = collections.Counter()
for g in sorted(F):
    print(f"{g:27}" + "  ".join(f"{F[g][c]:>10}" for c in cols)); tt.update(F[g])
print(f"{'TOTAL':27}" + "  ".join(f"{tt[c]:>10}" for c in cols))
print("tradable but not AI-scored (should be 0 except 8-K items that are not market-moving):", sum(F[g]['tradable'] - F[g]['ai_scored'] for g in F))
