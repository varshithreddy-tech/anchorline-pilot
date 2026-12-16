import re
import xml.etree.ElementTree as ET

from news import http, tickers
from news.types import RawItem

FEEDS = {
    "globenewswire": "https://www.globenewswire.com/RssFeed/orgclass/1/feedTitle/GlobeNewswire%20-%20News%20about%20Public%20Companies",
    "prnewswire": "https://www.prnewswire.com/rss/news-releases-list.rss",
}


def _clean(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", s).strip()


def parse_rss(xml_bytes: bytes, source_key: str, m: dict) -> list[RawItem]:
    root = ET.fromstring(xml_bytes)
    out = []
    for it in root.iter("item"):
        title = _clean(it.findtext("title", ""))
        link = (it.findtext("link", "") or "").strip()
        desc = _clean(it.findtext("description", ""))
        pub = http.parse_dt(it.findtext("pubDate", "")) or http.parse_dt(it.findtext("{http://purl.org/dc/elements/1.1/}date", ""))
        if not link or not pub:
            continue
        t, comp = tickers.resolve(title, desc, m)
        out.append(RawItem(source_key, link, title, desc[:1200], pub, ticker=t, company=comp))
    return out


BROWSER_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
                   "Accept": "application/rss+xml,application/xml;q=0.9,*/*;q=0.8", "Accept-Language": "en-US,en;q=0.9"}


def fetch(source_key: str, m: dict) -> list[RawItem]:
    r = http.get(FEEDS[source_key], headers=BROWSER_HEADERS if source_key == "globenewswire" else None)
    return parse_rss(r.content, source_key, m)
