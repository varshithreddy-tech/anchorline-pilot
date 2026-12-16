"""Job windows derived from the day's real open/close (Alpaca calendar), so early-close days and DST just work.
External schedulers call at fixed UTC times covering both DST regimes; each job only runs inside its window."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
M = lambda n: timedelta(minutes=n)  # noqa: E731


def windows(open_utc: datetime, close_utc: datetime) -> dict:
    return {
        "preopen": (open_utc - M(60), open_utc - M(1)),    # target: open - 30 min
        "open": (open_utc + M(3), open_utc + M(30)),       # target: open + 7 min
        "intraday": (open_utc + M(30), close_utc - M(30)), # every 30 min
        "close": (close_utc - M(30), close_utc - M(1)),    # target: close - 15 min
    }


def in_window(job: str, now: datetime, open_utc: datetime, close_utc: datetime) -> bool:
    lo, hi = windows(open_utc, close_utc)[job]
    return lo <= now <= hi


def slot_for(job: str, now: datetime, day: str) -> str:
    if job == "intraday":
        b = now.replace(minute=0 if now.minute < 30 else 30, second=0, microsecond=0)
        return f"{day}:intraday:{b.strftime('%H%M')}"
    return f"{day}:{job}"


def targets(open_utc: datetime, close_utc: datetime) -> dict:
    return {"preopen": open_utc - M(30), "open": open_utc + M(7), "close": close_utc - M(15)}


def fmt_ist(dt: datetime) -> str:
    return dt.astimezone(IST).strftime("%H:%M IST")


# Fixed UTC fire times for external schedulers (cover US standard time and daylight time, regular and early close).
# Each call is a no-op unless the market calendar says it is inside that job's window.
CRON_UTC = {
    "preopen":  {"hours": [13, 14], "minutes": [0, 15]},          # 13:00 (US summer) / 14:00 (US winter); :15 = retry if the first failed
    "open":     {"hours": [13, 14], "minutes": [37, 50]},         # open + 7 min; :50 = retry
    "intraday": {"hours": list(range(14, 21)), "minutes": [5, 35]},
    "close":    {"hours": [16, 17, 19, 20], "minutes": [45, 52]}, # 16:45/17:45 early close (summer/winter), 19:45/20:45 regular
}
