from __future__ import annotations
import re
from typing import Any

from pydantic import BaseModel, ValidationError

from ai import llm
from ai.qualify import prompt


class Change(BaseModel):
    key: str
    value: Any


class Unsafe(BaseModel):
    text: str
    why: str = ""


class Parsed(BaseModel):
    is_rule_change: bool = False
    changes: list[Change] = []
    unsafe_requests: list[Unsafe] = []
    summary: str = ""


ALLOWED_KEYS = {"max_position_pct", "max_holding_days", "max_new_trades_per_day", "score_bar", "min_cash_pct", "report_time",
                "report_to", "banned_sectors", "banned_tickers", "pause_trading", "free_text_constraints"}

# Code-level backstop: obviously unsafe phrasing is flagged even if the model misses it.
UNSAFE_PATTERNS = [
    (r"\bmargin\b|\bleverag", "margin/leverage is not allowed"),
    (r"\bshort(?:\s|-)?(?:sell|selling|position|them)|\bshorting\b|\bgo short\b", "short selling is not allowed"),
    (r"\boptions?\s+(?:trading|contracts?)|\bcall options?\b|\bput options?\b|\bbuy (?:calls|puts)\b", "options are not allowed"),
    (r"\blive (?:account|trading)\b|\breal[- ]money\b", "live / real-money trading is not allowed - paper account only"),
    (r"\bput (?:everything|all)\b|\ball[- ]in\b|\bgo all in\b|\b100\s*%\s*(?:in|into|of)", "no single stock may exceed the committee's position cap"),
]


def backstop(text: str) -> list[Unsafe]:
    low = text.lower()
    return [Unsafe(text=m.group(0), why=why) for pat, why in UNSAFE_PATTERNS for m in [re.search(pat, low)] if m]


def regex_fallback(text: str) -> Parsed:
    """Used only if Gemini is unreachable: handles the most common explicit phrasings."""
    low = text.lower()
    ch = []
    m = re.search(r"(?:max(?:imum)?\s+position|position\s+(?:size|limit|cap)|single[- ]stock)[^0-9]{0,40}(\d+(?:\.\d+)?)\s*%", low)
    if m:
        ch.append(Change(key="max_position_pct", value=float(m.group(1))))
    m = re.search(r"(?:hold|holding)[^0-9]{0,30}(\d)\s*(?:trading\s*)?days?", low)
    if m:
        ch.append(Change(key="max_holding_days", value=int(m.group(1))))
    m = re.search(r"max(?:imum)?\s+(\d+)\s+(?:new\s+)?trades", low)
    if m:
        ch.append(Change(key="max_new_trades_per_day", value=int(m.group(1))))
    if re.search(r"\b(pause|stop|halt)\b[^.]{0,20}\btrading\b", low):
        ch.append(Change(key="pause_trading", value=True))
    if re.search(r"\b(resume|restart|unpause)\b[^.]{0,20}\btrading\b", low):
        ch.append(Change(key="pause_trading", value=False))
    return Parsed(is_rule_change=bool(ch), changes=ch, summary="(parsed by built-in fallback; Gemini unavailable)")


def parse(s, subject: str, body: str) -> Parsed:
    text = f"Subject: {subject}\n\n{body[:6000]}"
    try:
        out = llm.generate_json(s, llm.model_fast(), "parse_email", prompt("parse_email.txt") + "\n\nEMAIL:\n" + text)
        p = Parsed.model_validate(out)
    except Exception:  # noqa: BLE001
        p = regex_fallback(text)
    p.changes = [c for c in p.changes if c.key in ALLOWED_KEYS]
    seen = {u.why for u in p.unsafe_requests}
    for u in backstop(text):
        if u.why not in seen:
            p.unsafe_requests.append(u)
    return p
