from datetime import datetime, timezone
from core import schedule as sc

OPEN = datetime(2026, 12, 15, 14, 30, tzinfo=timezone.utc)   # 09:30 ET winter
CLOSE = datetime(2026, 12, 15, 21, 0, tzinfo=timezone.utc)
EARLY = datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc)


def t(h, m, d=15):
    return datetime(2026, 12, d, h, m, tzinfo=timezone.utc)


def test_windows_winter():
    assert sc.in_window("preopen", t(14, 0), OPEN, CLOSE)
    assert not sc.in_window("preopen", t(13, 0), OPEN, CLOSE)       # summer-time fire: too early today
    assert sc.in_window("open", t(14, 37), OPEN, CLOSE)
    assert sc.in_window("intraday", t(15, 5), OPEN, CLOSE)
    assert not sc.in_window("intraday", t(20, 35), OPEN, CLOSE)
    assert sc.in_window("close", t(20, 45), OPEN, CLOSE)
    assert not sc.in_window("close", t(19, 45), OPEN, CLOSE)


def test_early_close_day():
    o = datetime(2026, 12, 24, 14, 30, tzinfo=timezone.utc)
    assert sc.in_window("close", t(17, 45, 24), o, EARLY)
    assert not sc.in_window("close", t(20, 45, 24), o, EARLY)


def test_slots_idempotent_key():
    assert sc.slot_for("intraday", t(15, 7), "2026-12-15") == sc.slot_for("intraday", t(15, 29), "2026-12-15")
    assert sc.slot_for("intraday", t(15, 31), "2026-12-15") != sc.slot_for("intraday", t(15, 7), "2026-12-15")
    assert sc.slot_for("preopen", t(14, 0), "2026-12-15") == "2026-12-15:preopen"


def test_ist_targets():
    tg = sc.targets(OPEN, CLOSE)
    assert sc.fmt_ist(tg["preopen"]) == "19:30 IST"
    assert sc.fmt_ist(tg["open"]) == "20:07 IST"
    assert sc.fmt_ist(tg["close"]) == "02:15 IST"
