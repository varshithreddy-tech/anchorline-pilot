"""Source registry, fetching (3 attempts, failures isolated), ingestion + dedupe into the DB."""
from __future__ import annotations
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from sqlalchemy import select

from core import config
from news import alpaca_news, dedupe, edgar, fda, tickers, wires
from storage.models import NewsItem, Source, now

DEFAULTS = [
    dict(key="sec_8k", name="SEC EDGAR 8-K filings", tier=1, kind="filing", trust=1.0,
         url="https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&output=atom",
         note="Tier 1: the event itself"),
    dict(key="globenewswire", name="GlobeNewswire (public companies)", tier=1, kind="press_release", trust=1.0,
         url=wires.FEEDS["globenewswire"], note="Tier 1: company press release wire"),
    dict(key="prnewswire", name="PR Newswire", tier=1, kind="press_release", trust=1.0,
         url=wires.FEEDS["prnewswire"], note="Tier 1: company press release wire"),
    dict(key="fda_press", name="FDA press releases", tier=1, kind="regulator", trust=1.0, url=fda.URL,
         note="Tier 1: regulator decisions"),
    dict(key="alpaca_news", name="Alpaca News API", tier=2, kind="news", trust=0.7,
         url=alpaca_news.URL, note="Tier 2: news reporting on events"),
]
FETCHERS = {
    "sec_8k": lambda m, since: edgar.fetch(m),
    "globenewswire": lambda m, since: wires.fetch("globenewswire", m),
    "prnewswire": lambda m, since: wires.fetch("prnewswire", m),
    "fda_press": lambda m, since: fda.fetch(m),
    "alpaca_news": lambda m, since: alpaca_news.fetch(since),
}
# Sources that answer 403 to our hosting provider's servers (tested 2026-12-16 from Vercel: browser-style User-Agent and four
# alternative RSS URLs all returned 403; the same feeds work from a home connection). They stay in the registry, are NOT fetched,
# and show as "blocked from server" on the Sources panel.
BLOCKED = {"globenewswire": "blocked from server: GlobeNewswire returns HTTP 403 to Vercel's IP addresses (all feed URLs and User-Agents tried)"}
# Business Wire dropped at setup: its public RSS hangs/blocks automated requests (verified 2026-12-15), so it fails the
# "allowed automated access" test. Its releases are mostly mirrored on the SEC 8-K feed and the other wires.
# Never auto-added: social media, forums, rumour blogs, paywalled outlets
EXCLUDED_DOMAINS = ("twitter.com", "x.com", "reddit.com", "stocktwits.com", "facebook.com", "youtube.com", "tiktok.com",
                    "wsj.com", "bloomberg.com", "ft.com", "barrons.com", "nytimes.com", "seekingalpha.com",
                    "marketwatch.com", "investors.com", "economist.com", "theinformation.com", "substack.com",
                    "medium.com", "telegram.org", "t.me", "discord.com", "4chan.org")


def ensure_sources(s):
    have = {x.key: x for x in s.execute(select(Source)).scalars()}
    for d in DEFAULTS:
        if d["key"] not in have:
            s.add(Source(start_trust=d["trust"], **d))
    s.flush()


def domain_of(url: str) -> str:
    h = (urlparse(url).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def source_for_item(s, base: Source, item: "RawItem") -> Source:  # noqa: F821
    """Alpaca News items from a known publisher (Benzinga, Reuters, AP, the wires, sec.gov, fda.gov, company IR sites) take the Alpaca News
    trust (0.7). An unknown domain becomes its own source at trust 0.3. Paywalled / social domains are excluded."""
    from news import links
    if base.key != "alpaca_news":
        return base
    dom = domain_of(item.url)
    if dom and any(dom == d or dom.endswith("." + d) for d in EXCLUDED_DOMAINS):
        return None  # paywalled / social: not allowed
    if not dom or links.is_known_publisher(dom):
        return base
    return add_outside_source(s, item.url) if s is not None else base


def add_outside_source(s, url: str) -> Source | None:
    """A link found on a website that is not one of our feeds becomes its own source at the starting trust 0.3."""
    dom = domain_of(url)
    if not dom or any(dom == d or dom.endswith("." + d) for d in EXCLUDED_DOMAINS):
        return None
    key = "web:" + dom
    src = s.execute(select(Source).where(Source.key == key)).scalar_one_or_none()
    if src is None:
        nt = config.defaults()["new_source_trust"]
        src = Source(key=key, name=dom, tier=3, kind="news_site", url="https://" + dom, trust=nt, start_trust=nt,
                     auto_added=True, note="Auto-added: link from a website outside our feeds; trust starts at 0.3")
        s.add(src)
        s.flush()
    return src


def _fetch_one(key, m, since, attempts=3):
    last = None
    for i in range(attempts):
        try:
            return FETCHERS[key](m, since), None
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(0.7 * (2 ** i))
    return [], f"{type(last).__name__}: {str(last)[:200]}"


def fetch_all(s, since: datetime | None, budget=None) -> list[dict]:
    """Fetch every enabled source; one failure never stops the rest. Returns stats per source."""
    ensure_sources(s)
    m = tickers.load(s)
    stats = []
    for src in s.execute(select(Source).where(Source.tier <= 2).order_by(Source.id)).scalars():
        if src.key not in FETCHERS:
            continue
        if src.key in BLOCKED:
            src.last_status, src.last_error, src.last_checked, src.last_items = "blocked", BLOCKED[src.key], now(), 0
            stats.append(dict(source=src.key, fetched=0, with_ticker=0, new=0, failure="", blocked=True))
            continue
        if budget and budget.expired():
            stats.append(dict(source=src.key, fetched=0, with_ticker=0, new=0, failure="skipped: time budget"))
            continue
        items, err = _fetch_one(src.key, m, since)
        src.last_checked = now()
        src.last_status = "ok" if not err else "failed"
        src.last_error = err or ""
        src.last_items = len(items)
        new = 0
        withtk = sum(1 for i in items if i.ticker)
        for it in items:
            if not it.published_at:
                continue
            if s.execute(select(NewsItem.id).where(NewsItem.url == it.url[:1000])).first():
                continue
            owner = source_for_item(s, src, it)
            if owner is None:
                continue
            s.add(NewsItem(source_id=owner.id, url=it.url[:1000], title=it.title[:2000], summary=(it.summary or "")[:3000],
                           published_at=it.published_at, ticker=it.ticker, company=it.company[:300],
                           status="NEW" if it.ticker else "NO_TICKER"))
            new += 1
        s.flush()
        stats.append(dict(source=src.key, fetched=len(items), with_ticker=withtk, new=new, failure=err or ""))
    return stats


def dedupe_recent(s, hours: float = 48):
    """Mark duplicates among recent NEW items; keep earliest original (filing/press release preferred)."""
    cutoff = now() - timedelta(hours=hours)
    rows = s.execute(select(NewsItem).where(NewsItem.published_at >= cutoff, NewsItem.ticker.is_not(None),
                                            NewsItem.status.in_(["NEW", "DUPLICATE", "SHORTLISTED", "SCORED", "FILTERED_OUT"]))).scalars().all()
    by_id = {r.id: r for r in rows}
    items = [dict(id=r.id, ticker=r.ticker, title=r.title, published_at=r.published_at, tier=r.source.tier,
                  kind="filing" if r.source.kind == "filing" else "") for r in rows]
    n = 0
    for g in dedupe.cluster(items):
        if len(g) < 2:
            continue
        orig = dedupe.pick_original(g)
        for it in g:
            row = by_id[it["id"]]
            if it["id"] != orig["id"] and row.status == "NEW":
                row.status = "DUPLICATE"
                row.duplicate_of = orig["id"]
                n += 1
    s.flush()
    return n
