"""Failure log for model calls: kind + raw error/response. Written with its own session so it survives rollbacks."""
from __future__ import annotations

LOG: list[dict] = []        # in-process copy (used by replay scripts and tests)


def record(kind: str, purpose: str, model: str, message: str = "", raw: str = "", items: int = 0, attempt: int = 1, recovered: bool = False):
    row = dict(kind=kind, purpose=purpose, model=model, message=str(message)[:1500], raw=str(raw)[:3000], items=items,
               attempt=attempt, recovered=recovered)
    LOG.append(row)
    try:
        from storage.db import session
        from storage.models import LLMFailure
        with session() as fs:
            obj = LLMFailure(**row)
            fs.add(obj)
            fs.flush()
            row["id"] = obj.id
    except Exception:  # noqa: BLE001  logging must never break a run
        pass
    return row


def mark_recovered(rows: list[dict]):
    """A later attempt of the same call succeeded: flag its earlier failures as recovered (memory + DB)."""
    ids = [r["id"] for r in rows if r.get("id")]
    for r in rows:
        r["recovered"] = True
    if not ids:
        return
    try:
        from storage.db import session
        from storage.models import LLMFailure
        with session() as fs:
            for obj in fs.query(LLMFailure).filter(LLMFailure.id.in_(ids)):
                obj.recovered = True
    except Exception:  # noqa: BLE001
        pass


def classify_exception(e: Exception) -> str:
    msg = f"{type(e).__name__} {e}".lower()
    code = getattr(e, "code", None)
    if code == 429 or "429" in msg or "resource_exhausted" in msg or "rate limit" in msg or "quota" in msg:
        return "rate_limit_429"
    if code in (401, 403) or "api key" in msg and "invalid" in msg:
        return "auth"
    if "timeout" in msg or "timed out" in msg or code == 504 or "deadline" in msg:
        return "timeout"
    if isinstance(code, int) and code >= 500 or "503" in msg or "unavailable" in msg or "overloaded" in msg:
        return "server_error"
    if "json" in msg or "expecting" in msg or "delimiter" in msg:
        return "invalid_json"
    return "other"
