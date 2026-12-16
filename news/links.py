"""Link quality: the link on a trade must be the actual article / filing / press release, not a topic, tag, quote or listing page."""
from __future__ import annotations
import re
from urllib.parse import urlparse

LISTING_SEGMENTS = {"theme", "themes", "topic", "topics", "tag", "tags", "category", "categories", "quote", "quotes", "symbol", "symbols",
                    "stocks", "stock", "ticker", "tickers", "search", "markets", "market", "sector", "sectors", "industry", "channel",
                    "channels", "section", "sections", "archive", "archives", "page", "feed", "rss", "news", "latest", "trending", "company", "companies"}
ARTICLE_EXT = (".htm", ".html", ".php", ".aspx", ".shtml")


def article_check(url: str) -> tuple[bool, str]:
    """(ok, why). sec.gov must be an EDGAR filing path; anything else needs an article-like path (slug with several words, an id, or a page file)."""
    u = urlparse(url or "")
    host = (u.hostname or "").lower()
    if not host or u.scheme not in ("http", "https"):
        return False, "not a web link"
    path = u.path or "/"
    segs = [x for x in path.split("/") if x]
    if host.endswith("sec.gov"):
        return ("/archives/edgar/data/" in path.lower(), "not an EDGAR filing page")
    if not segs:
        return False, "site home page"
    if segs[0].lower() in LISTING_SEGMENTS and len(segs) <= 2:
        return False, f"'{segs[0]}' listing/topic page"
    last = segs[-1].lower()
    if last.endswith(ARTICLE_EXT):
        return True, "ok"
    words = [w for w in re.split(r"[-_]", last) if w]
    if len(words) >= 3 or re.search(r"\d{5,}", last) or (len(segs) >= 3 and re.search(r"\d{4}", path)):
        return True, "ok"
    return False, "path does not look like an article, filing or press release"


KNOWN_PUBLISHERS = ("benzinga.com", "reuters.com", "apnews.com", "ap.org", "sec.gov", "prnewswire.com", "businesswire.com",
                    "globenewswire.com", "fda.gov", "alpaca.markets", "accessnewswire.com")


def is_known_publisher(domain: str) -> bool:
    """Benzinga, Reuters, AP, the wires, sec.gov, fda.gov, or a company investor-relations / newsroom site."""
    d = (domain or "").lower()
    if any(d == k or d.endswith("." + k) for k in KNOWN_PUBLISHERS):
        return True
    first = d.split(".")[0]
    return first in ("ir", "investor", "investors", "investorrelations", "press", "newsroom", "pressroom", "media", "corporate") or "investor" in d
