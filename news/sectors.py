"""Sector per company from SEC submissions data (SIC code + description), cached in the DB, mapped to plain sectors.
Used by the HARD banned-sector filter (code); the AI check in the qualify prompt stays as a second layer."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone

from news import http, tickers
from storage.db import kv_get, kv_set

SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
CACHE_DAYS = 90
SECTORS = ["Technology", "Healthcare", "Financials", "Energy", "Utilities", "Real Estate", "Materials", "Industrials",
           "Consumer Discretionary", "Consumer Staples", "Communication Services", "Other"]

# (low, high, sector) - first match wins, so specific ranges come before the broad ones.
_RANGES = [
    (100, 999, "Consumer Staples"),
    (1000, 1099, "Materials"), (1200, 1299, "Energy"), (1300, 1399, "Energy"), (1400, 1499, "Materials"),
    (1500, 1799, "Industrials"),
    (2000, 2199, "Consumer Staples"), (2200, 2399, "Consumer Discretionary"), (2400, 2499, "Materials"),
    (2500, 2599, "Consumer Discretionary"), (2600, 2699, "Materials"), (2700, 2799, "Communication Services"),
    (2830, 2839, "Healthcare"), (2840, 2849, "Consumer Staples"), (2800, 2899, "Materials"), (2900, 2999, "Energy"),
    (3000, 3299, "Materials"), (3300, 3399, "Materials"), (3400, 3499, "Industrials"),
    (3570, 3579, "Technology"), (3500, 3599, "Industrials"),
    (3630, 3639, "Consumer Discretionary"), (3651, 3652, "Consumer Discretionary"), (3600, 3659, "Industrials"), (3660, 3699, "Technology"),
    (3710, 3719, "Consumer Discretionary"), (3700, 3799, "Industrials"),
    (3810, 3819, "Industrials"), (3820, 3839, "Technology"), (3840, 3859, "Healthcare"), (3860, 3869, "Technology"),
    (3800, 3899, "Consumer Discretionary"), (3900, 3999, "Consumer Discretionary"),
    (4800, 4829, "Communication Services"), (4830, 4899, "Communication Services"),
    (4950, 4959, "Industrials"), (4900, 4999, "Utilities"), (4000, 4799, "Industrials"),
    (5120, 5129, "Healthcare"), (5140, 5149, "Consumer Staples"), (5040, 5049, "Technology"), (5000, 5199, "Industrials"),
    (5400, 5499, "Consumer Staples"), (5900, 5912, "Consumer Staples"), (5200, 5999, "Consumer Discretionary"),
    (6500, 6599, "Real Estate"), (6798, 6798, "Real Estate"), (6792, 6792, "Energy"), (6000, 6799, "Financials"),
    (7000, 7099, "Consumer Discretionary"), (7200, 7299, "Consumer Discretionary"), (7310, 7319, "Communication Services"),
    (7370, 7379, "Technology"), (7300, 7399, "Industrials"), (7500, 7599, "Consumer Discretionary"),
    (7800, 7841, "Communication Services"), (7900, 7999, "Consumer Discretionary"),
    (8000, 8099, "Healthcare"), (8200, 8299, "Consumer Discretionary"), (8731, 8731, "Healthcare"), (8700, 8799, "Industrials"),
    (9000, 9999, "Other"),
]
# words a committee might use in a ban -> our sector names
ALIASES = {"tech": "Technology", "technology": "Technology", "software": "Technology", "semiconductors": "Technology",
           "health": "Healthcare", "healthcare": "Healthcare", "health care": "Healthcare", "pharma": "Healthcare",
           "pharmaceuticals": "Healthcare", "biotech": "Healthcare", "biotechnology": "Healthcare",
           "finance": "Financials", "financial": "Financials", "financials": "Financials", "banks": "Financials", "banking": "Financials",
           "oil": "Energy", "oil and gas": "Energy", "oil & gas": "Energy", "energy": "Energy", "utility": "Utilities", "utilities": "Utilities",
           "real estate": "Real Estate", "reit": "Real Estate", "reits": "Real Estate", "materials": "Materials", "mining": "Materials",
           "industrial": "Industrials", "industrials": "Industrials", "consumer discretionary": "Consumer Discretionary",
           "consumer staples": "Consumer Staples", "communication": "Communication Services", "communications": "Communication Services",
           "communication services": "Communication Services", "telecom": "Communication Services", "media": "Communication Services"}


def sector_for_sic(sic) -> str:
    try:
        n = int(sic)
    except (TypeError, ValueError):
        return "Unknown"
    for lo, hi, name in _RANGES:
        if lo <= n <= hi:
            return name
    return "Other"


def canon_ban(name: str) -> str:
    n = (name or "").strip().lower()
    return ALIASES.get(n) or next((x for x in SECTORS if x.lower() == n), name.strip())


def cik_for(ticker: str, m: dict) -> int | None:
    for cik, t in m["by_cik"].items():
        if t == ticker:
            return cik
    return None


def lookup(s, ticker: str, m: dict | None = None) -> dict:
    """{'sic': '3674', 'desc': 'Semiconductors...', 'sector': 'Technology'} or {'sector': 'Unknown'} when SEC has nothing. Cached 90 days."""
    key = f"sic:{ticker}"
    c = kv_get(s, key)
    if c and datetime.fromisoformat(c["at"]) > datetime.now(timezone.utc) - timedelta(days=CACHE_DAYS):
        return c
    m = m or tickers.load(s)
    out = {"sic": "", "desc": "", "sector": "Unknown", "at": datetime.now(timezone.utc).isoformat()}
    cik = cik_for(ticker, m)
    if cik:
        try:
            j = http.get(SUBMISSIONS.format(cik=cik), sec=True).json()
            sic = str(j.get("sic") or "")
            out.update(sic=sic, desc=j.get("sicDescription") or "", sector=sector_for_sic(sic) if sic else "Unknown")
        except Exception:  # noqa: BLE001
            return out          # not cached on failure: try again next time; caller treats Unknown as blocked when a sector ban is active
    kv_set(s, key, out)
    return out


def banned_match(info: dict, banned_sectors: list[str]) -> str | None:
    """Reason string if info falls in a banned sector (by sector name or SIC description), else None. Unknown sector + any ban => blocked."""
    if not banned_sectors:
        return None
    wanted = {canon_ban(b) for b in banned_sectors}
    sector = info.get("sector", "Unknown")
    desc = (info.get("desc") or "").lower()
    if sector == "Unknown":
        return "sector unknown (SEC has no SIC code) and a sector ban is active: blocked to be safe"
    if sector in wanted:
        return f"sector {sector} is banned (SIC {info.get('sic')} {info.get('desc')})"
    for b in banned_sectors:
        b = b.strip().lower()
        if len(b) >= 5 and b in desc:
            return f"'{b}' banned: matches SIC description '{info.get('desc')}'"
    return None
