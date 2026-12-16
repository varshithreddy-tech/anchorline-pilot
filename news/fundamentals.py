"""Market capitalisation = SEC shares outstanding (dei:EntityCommonStockSharesOutstanding, latest filing) x last price. Cached 14 days."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone

from news import http, tickers
from storage.db import kv_get, kv_set

URL = "https://data.sec.gov/api/xbrl/companyconcept/CIK{cik:010d}/dei/EntityCommonStockSharesOutstanding.json"


def shares_outstanding(s, ticker: str, m: dict | None = None) -> float | None:
    key = f"shares:{ticker}"
    if s is not None:
        c = kv_get(s, key)
        if c and datetime.fromisoformat(c["at"]) > datetime.now(timezone.utc) - timedelta(days=14):
            return c.get("shares")
    m = m or tickers.load(s)
    cik = next((c for c, t in m["by_cik"].items() if t == ticker), None)
    shares = None
    if cik:
        try:
            rows = http.get(URL.format(cik=cik), sec=True).json()["units"]["shares"]
            last_end = max(r["end"] for r in rows)
            shares = float(sum({r["val"] for r in rows if r["end"] == last_end}))     # several share classes -> sum of distinct values
        except Exception:  # noqa: BLE001
            return None
    if s is not None and shares:
        kv_set(s, key, {"shares": shares, "at": datetime.now(timezone.utc).isoformat()})
    return shares


def market_cap(s, ticker: str, price: float | None) -> float | None:
    sh = shares_outstanding(s, ticker)
    return sh * price if sh and price else None
