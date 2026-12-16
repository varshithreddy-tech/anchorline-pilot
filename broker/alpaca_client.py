"""Alpaca PAPER client. Refuses to start if anything points at a live endpoint."""
from __future__ import annotations
import time
from datetime import date, datetime, timedelta, timezone

from core.config import env

PAPER_URL = "https://paper-api.alpaca.markets"


class LiveAccountRefused(RuntimeError):
    pass


def assert_paper():
    url = (env("ALPACA_BASE_URL", PAPER_URL)).rstrip("/")
    if url != PAPER_URL and url != PAPER_URL + "/v2":
        raise LiveAccountRefused(f"Refusing to start: ALPACA_BASE_URL={url!r} is not the paper endpoint {PAPER_URL}")
    if "paper" not in url:
        raise LiveAccountRefused("Refusing to start: not a paper endpoint")


def retry(fn, attempts=3, base=0.8, what="call"):
    last = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            last = e
            msg = str(e).lower()
            # no point retrying client errors like 403/422 "insufficient"
            if any(x in msg for x in ("insufficient", "forbidden", "unauthorized", "422", "40110000")):
                break
            time.sleep(base * (2 ** i))
    raise last


_trading = None
_data = None


def trading():
    global _trading
    assert_paper()
    if _trading is None:
        from alpaca.trading.client import TradingClient
        _trading = TradingClient(env("ALPACA_API_KEY"), env("ALPACA_SECRET_KEY"), paper=True)
    return _trading


def data():
    global _data
    assert_paper()
    if _data is None:
        from alpaca.data.historical import StockHistoricalDataClient
        _data = StockHistoricalDataClient(env("ALPACA_API_KEY"), env("ALPACA_SECRET_KEY"))
    return _data


def get_account():
    return retry(lambda: trading().get_account(), what="account")


def get_clock():
    return retry(lambda: trading().get_clock(), what="clock")


def get_calendar(start: date, end: date):
    from alpaca.trading.requests import GetCalendarRequest
    return retry(lambda: trading().get_calendar(GetCalendarRequest(start=start, end=end)))


def trading_days_between(start: date, end: date) -> list[date]:
    return [c.date for c in get_calendar(start, end)]


def next_trading_days(n=10, frm: date | None = None):
    frm = frm or datetime.now(timezone.utc).date()
    cal = get_calendar(frm, frm + timedelta(days=n * 3 + 10))
    return cal[:n]


def today_session():
    """(calendar_entry_or_None, clock). Calendar open/close are tz-naive ET datetimes in alpaca-py;
    clock timestamps are aware. We return aware UTC open/close as well."""
    clock = get_clock()
    ts = clock.timestamp
    today_et = ts.astimezone(_et()).date()
    cal = get_calendar(today_et, today_et)
    if not cal:
        return None, clock, None, None
    c = cal[0]
    open_utc = _to_utc_et(c.open)
    close_utc = _to_utc_et(c.close)
    return c, clock, open_utc, close_utc


def previous_close(today_et):
    """UTC close time of the last regular session before today_et (None if the calendar is empty)."""
    from datetime import timedelta
    cal = get_calendar(today_et - timedelta(days=10), today_et - timedelta(days=1))
    return _to_utc_et(cal[-1].close) if cal else None


def _et():
    from zoneinfo import ZoneInfo
    return ZoneInfo("America/New_York")


def _to_utc_et(dt):
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_et())
    return dt.astimezone(timezone.utc)
