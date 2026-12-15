"""SEC company_tickers.json mapping (cached in the DB)."""
import re
from datetime import datetime, timedelta, timezone

from news import http
from storage.db import kv_get, kv_set

URL = "https://www.sec.gov/files/company_tickers.json"
_cache = None
_SUFFIX = re.compile(r"\b(inc|incorporated|corp|corporation|co|company|ltd|limited|plc|holdings|group|llc|lp|the|class [a-c]|common stock|n\.?v\.?|s\.?a\.?)\b\.?", re.I)


def norm(name: str) -> str:
    n = name.lower().replace("&", " and ")
    n = re.sub(r"[^a-z0-9 ]", " ", n)
    n = _SUFFIX.sub(" ", n)
    return re.sub(r"\s+", " ", n).strip()


def load(s=None) -> dict:
    """Returns {'by_cik': {int: ticker}, 'by_name': {norm: ticker}, 'tickers': {ticker: name}}."""
    global _cache
    if _cache:
        return _cache
    raw = None
    if s is not None:
        c = kv_get(s, "company_tickers")
        if c and datetime.fromisoformat(c["at"]) > datetime.now(timezone.utc) - timedelta(days=3):
            raw = c["data"]
    if raw is None:
        raw = http.get(URL, sec=True).json()
        if s is not None:
            kv_set(s, "company_tickers", {"at": datetime.now(timezone.utc).isoformat(), "data": raw})
    by_cik, by_name, tickers = {}, {}, {}
    for row in raw.values():
        t = row["ticker"].upper()
        by_cik.setdefault(int(row["cik_str"]), t)
        nn = norm(row["title"])
        if len(nn) >= 5:
            by_name.setdefault(nn, t)
        tickers[t] = row["title"]
    _cache = {"by_cik": by_cik, "by_name": by_name, "tickers": tickers}
    return _cache


def set_cache(m):  # tests
    global _cache
    _cache = m


_EXCH = re.compile(r"\((?:NASDAQ|Nasdaq|NYSE(?: American| Arca)?|NYSEAMERICAN|AMEX|OTC[A-Z]*)\s*(?:GS|GM|CM)?\s*[:\-]\s*([A-Z][A-Z.\-]{0,5})\)")
_EXCH2 = re.compile(r"\b(?:NASDAQ|NYSE)\s*:\s*([A-Z][A-Z.]{0,4})\b")


def ticker_from_text(text: str, m: dict) -> str | None:
    for rx in (_EXCH, _EXCH2):
        found = rx.findall(text or "")
        for t in found:
            t = t.replace("-", ".").upper()
            if t in m["tickers"]:
                return t
    return None


def company_in_text(text: str, m: dict) -> tuple[str | None, str]:
    """Longest company-name match (1-5 word n-grams) on word boundaries."""
    words = norm(text).split()
    for n in range(5, 0, -1):
        for i in range(0, len(words) - n + 1):
            cand = " ".join(words[i:i + n])
            if cand in m["by_name"] and len(cand) >= 5:
                return m["by_name"][cand], cand
    return None, ""


def resolve(title: str, summary: str, m: dict, cik: int | None = None, name: str = "") -> tuple[str | None, str]:
    if cik and cik in m["by_cik"]:
        t = m["by_cik"][cik]
        return t, m["tickers"].get(t, name)
    t = ticker_from_text(f"{title} {summary}", m)
    if t:
        return t, m["tickers"].get(t, "")
    t, c = company_in_text(f"{title}. {summary}", m)
    if t:
        return t, m["tickers"].get(t, c)
    return None, ""
