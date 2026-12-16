import re
import time
import xml.etree.ElementTree as ET

from news import http, tickers
from news.types import RawItem

FEED = "https://www.sec.gov/cgi-bin/browse-edgar"
NS = {"a": "http://www.w3.org/2005/Atom"}
TITLE_RX = re.compile(r"^(?P<form>[\w\-/]+)\s+-\s+(?P<name>.+?)\s+\((?P<cik>\d+)\)\s+\((?P<role>[^)]+)\)")
MOVE_ITEMS = ("1.01", "1.02", "2.01", "2.02", "2.03", "3.01", "5.01", "5.02", "7.01", "8.01")


def fetch(m: dict, count: int = 100) -> list[RawItem]:
    r = http.get(FEED, sec=True, params={"action": "getcurrent", "type": "8-K", "company": "", "dateb": "",
                                         "owner": "include", "start": 0, "count": count, "output": "atom"})
    root = ET.fromstring(r.content)
    out = []
    for e in root.findall("a:entry", NS):
        title = (e.findtext("a:title", "", NS) or "").strip()
        mm = TITLE_RX.match(title)
        if not mm or mm.group("role").lower() != "filer":  # each filing appears for filer + other roles
            continue
        link = e.find("a:link", NS).get("href")
        updated = http.parse_dt(e.findtext("a:updated", "", NS))
        cik = int(mm.group("cik"))
        t, comp = tickers.resolve(title, "", m, cik=cik, name=mm.group("name"))
        out.append(RawItem("sec_8k", link, f"{mm.group('name')} files {mm.group('form')}", "", updated,
                           ticker=t, company=mm.group("name"), extra={"cik": cik, "form": mm.group("form")}))
    return out


def fetch_detail(url: str, max_chars: int = 3500) -> tuple[list[str], str]:
    """Open the filing index, read the Items, then the press-release exhibit (or main doc) excerpt."""
    idx = http.get(url, sec=True).text
    items = sorted(set(re.findall(r"Item\s+(\d\.\d\d)", idx)))
    time.sleep(0.15)
    base = url.rsplit("/", 1)[0]
    docs = re.findall(r'href="(/Archives/edgar/data/[^"]+\.(?:htm|html|txt))"', idx)
    pick = None
    for d in docs:
        if re.search(r"(ex-?99|ex99)", d, re.I):
            pick = d
            break
    if not pick:
        for d in docs:
            if "-index" not in d:
                pick = d
                break
    text = ""
    if pick:
        try:
            raw = http.get("https://www.sec.gov" + pick, sec=True, timeout=20).text
            raw = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
            raw = re.sub(r"<[^>]+>", " ", raw)
            raw = re.sub(r"&nbsp;|&#160;", " ", raw)
            text = re.sub(r"\s+", " ", raw).strip()[:max_chars]
        except Exception:  # noqa: BLE001
            text = ""
    return items, text


def relevant(items: list[str]) -> bool:
    return any(i in MOVE_ITEMS for i in items) if items else True


ITEM_HINTS = {
    "1.01": "entry into a material agreement; may be the first announcement of a deal",
    "2.01": "completion of an acquisition/disposition; normally a deal ANNOUNCED EARLIER (not new unless terms changed)",
    "2.02": "results of operations (earnings)",
    "5.02": "officer/director change",
    "8.01": "other events",
}


def item_hint(items: list[str]) -> str:
    return "; ".join(f"{i} = {ITEM_HINTS[i]}" for i in items if i in ITEM_HINTS)
