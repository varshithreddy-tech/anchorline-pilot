from datetime import datetime, timedelta, timezone

from core.config import env
from news import http
from news.types import RawItem

URL = "https://data.alpaca.markets/v1beta1/news"


def fetch(since: datetime | None = None, limit: int = 50) -> list[RawItem]:
    start = since or (datetime.now(timezone.utc) - timedelta(hours=24))
    r = http.get(URL, headers={"APCA-API-KEY-ID": env("ALPACA_API_KEY"), "APCA-API-SECRET-KEY": env("ALPACA_SECRET_KEY")},
                 params={"start": start.isoformat().replace("+00:00", "Z"), "limit": limit, "sort": "desc",
                         "include_content": "false", "exclude_contentless": "true"})
    out = []
    for n in r.json().get("news", []):
        syms = n.get("symbols") or []
        if len(syms) != 1 or not n.get("url"):  # roundups / multi-ticker stories are not a single company event
            continue
        pub = http.parse_dt(n.get("created_at"))
        out.append(RawItem("alpaca_news", n["url"], n.get("headline", ""), (n.get("summary") or "")[:1200], pub,
                           ticker=syms[0].upper(), extra={"outlet": n.get("source", "")}))
    return out
