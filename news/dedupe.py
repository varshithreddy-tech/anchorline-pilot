import re

STOP = {"the", "a", "an", "of", "to", "and", "in", "for", "on", "at", "by", "with", "as", "its", "inc", "corp"}


def toks(title: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9$%.]+", title.lower()) if w not in STOP and len(w) > 1}


def similar(a: str, b: str, th: float = 0.4) -> bool:
    ta, tb = toks(a), toks(b)
    if not ta or not tb:
        return False
    return len(ta & tb) / len(ta | tb) >= th


def pick_original(items: list[dict]) -> dict:
    """Prefer filing/press release (lowest tier number), then earliest published."""
    return sorted(items, key=lambda i: (i["tier"], i["published_at"]))[0]


def cluster(items: list[dict], window_hours: float = 36) -> list[list[dict]]:
    """items: dicts with id, ticker, title, published_at, tier. Same ticker, close in time, similar title.
    Filings (tier 1 'sec_8k') have bland titles, so a filing is also merged with a same-ticker story
    published within 3 hours after it (the news reports the filing)."""
    groups: list[list[dict]] = []
    for it in sorted(items, key=lambda i: i["published_at"]):
        placed = False
        for g in groups:
            if g[0]["ticker"] != it["ticker"]:
                continue
            gap = abs((it["published_at"] - g[0]["published_at"]).total_seconds()) / 3600
            if gap > window_hours:
                continue
            near_filing = (g[0].get("kind") == "filing" or it.get("kind") == "filing") and gap <= 3 and \
                (g[0]["tier"] != it["tier"])
            if any(similar(it["title"], x["title"]) for x in g) or near_filing:
                g.append(it)
                placed = True
                break
        if not placed:
            groups.append([it])
    return groups
