import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from core.config import env

GENERIC_UA = "AnchorlinePilot/1.0 (paper-trading research pilot)"


def sec_ua() -> str:
    # SEC requires a descriptive User-Agent with contact details
    return f"Anchorline Capital pilot {env('SYSTEM_EMAIL_INBOX_ADDRESS') or env('SYSTEM_EMAIL', 'contact-unset@example.com')}"


def get(url: str, *, headers: dict | None = None, params: dict | None = None, attempts: int = 3,
        timeout: float = 15.0, sec: bool = False) -> httpx.Response:
    h = {"User-Agent": sec_ua() if sec else GENERIC_UA, "Accept": "*/*"}
    h.update(headers or {})
    last = None
    for i in range(attempts):
        try:
            r = httpx.get(url, headers=h, params=params, timeout=timeout, follow_redirects=True)
            if r.status_code in (429, 500, 502, 503, 504):
                raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
            r.raise_for_status()
            return r
        except Exception as e:  # noqa: BLE001
            last = e
            if isinstance(e, httpx.HTTPStatusError) and e.response.status_code in (401, 403, 404):
                break
            time.sleep(0.7 * (2 ** i))
    raise last


def parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except Exception:  # noqa: BLE001
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:  # noqa: BLE001
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def link_opens(url: str) -> tuple[bool, str]:
    """Used before a trade: the news link must open without login."""
    try:
        r = get(url, attempts=2, timeout=12, sec="sec.gov" in url)
        if r.status_code >= 400:
            return False, f"HTTP {r.status_code}"
        final = str(r.url).lower()
        if any(x in final for x in ("/login", "/signin", "/subscribe", "paywall")):
            return False, "redirected to login/paywall"
        return True, "ok"
    except Exception as e:  # noqa: BLE001
        return False, str(e)[:120]
