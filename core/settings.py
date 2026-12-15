"""Versioned settings store."""
from core import config
from storage.models import Setting, now
from sqlalchemy import select


def current(s) -> tuple[int, dict]:
    row = s.execute(select(Setting).order_by(Setting.version.desc()).limit(1)).scalar_one_or_none()
    if row is None:
        row = Setting(version=1, values=config.defaults(), changed_keys=[], source="defaults", note="initial defaults")
        s.add(row)
        s.flush()
    merged = {**config.defaults(), **row.values}
    return row.version, merged


def apply(s, changes: dict, source: str, note: str = "") -> int:
    ver, vals = current(s)
    new = {**vals, **changes}
    row = Setting(version=ver + 1, values=new, changed_keys=sorted(changes), source=source, note=note, created_at=now())
    s.add(row)
    s.flush()
    return row.version


def history(s):
    return s.execute(select(Setting).order_by(Setting.version.desc())).scalars().all()
