"""AI reads news into the qualification form; code computes score and decides (core/rules.py)."""
from __future__ import annotations
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from ai import llm

PROMPTS = Path(__file__).parent / "prompts"
EVENT_TYPES = ["earnings_beat", "earnings_miss", "guidance_raise", "guidance_cut", "large_contract", "regulatory_approval",
               "regulatory_rejection", "acquisition_target", "buyback", "insider_buying", "partnership", "other"]


class Form(BaseModel):
    ticker: str
    event_type: Literal["earnings_beat", "earnings_miss", "guidance_raise", "guidance_cut", "large_contract",
                        "regulatory_approval", "regulatory_rejection", "acquisition_target", "buyback",
                        "insider_buying", "partnership", "other"] = "other"
    is_new_information: bool
    is_fact_not_opinion: bool
    direction: Literal["positive", "negative", "neutral"]
    materiality: int = Field(ge=1, le=5)
    reason: str
    source_url: str = ""
    published_at: str = ""
    violates_constraints: bool = False
    constraint_note: str = ""


class _Row(Form):
    index: int


class _Batch(BaseModel):
    results: list[_Row]


class _Keep(BaseModel):
    keep: list[int]


def prompt(name: str) -> str:
    return (PROMPTS / name).read_text(encoding="utf-8")


def headline_filter(s, items: list[dict]) -> list[int]:
    """Fast model: which headlines deserve a closer look. items: {title, ticker, source}."""
    if not items:
        return []
    lines = "\n".join(f"{i}. [{x['ticker']}] ({x['source']}) {x['title'][:200]}" for i, x in enumerate(items))
    out = llm.generate_json(s, llm.model_fast(), "headline_filter", prompt("filter.txt") + "\n\nITEMS:\n" + lines, schema=_Keep)
    try:
        keep = _Keep.model_validate(out).keep
    except ValidationError:
        keep = list(range(len(items)))
    return [i for i in keep if 0 <= i < len(items)]


def judge(s, items: list[dict], settings: dict) -> dict[int, Form | None]:
    """Stronger model fills the form for shortlisted items (batched). items: {title, summary, text, ticker, company, url, published_at, source}."""
    if not items:
        return {}
    cons = settings.get("free_text_constraints") or []
    head = prompt("qualify.txt").replace("{constraints}", "\n".join(f"- {c}" for c in cons) or "- (none)") \
        .replace("{banned_sectors}", ", ".join(settings.get("banned_sectors") or []) or "none") \
        .replace("{banned_tickers}", ", ".join(settings.get("banned_tickers") or []) or "none")
    results: dict[int, Form | None] = {}
    BATCH = 5
    for start in range(0, len(items), BATCH):
        chunk = items[start:start + BATCH]
        body = []
        for j, x in enumerate(chunk):
            body.append(f"### ITEM {j}\nticker: {x['ticker']} ({x.get('company', '')})\nsource: {x['source']}\npublished: {x['published_at']}\n"
                        f"url: {x['url']}\nheadline: {x['title']}\nsummary: {x.get('summary', '')[:1200]}\ntext: {x.get('text', '')[:3000]}")
        rows = []
        for _attempt in range(2):  # one retry if the model returns an incomplete batch
            out = llm.generate_json(s, llm.model_judge(), "qualify_judge", head + "\n\n" + "\n\n".join(body), schema=_Batch)
            rows = out.get("results", []) if isinstance(out, dict) else []
            if len(rows) >= len(chunk):
                break
        for r in rows:
            try:
                row = _Row.model_validate(r)
            except ValidationError:
                continue
            if row.index in range(len(chunk)):
                it = chunk[row.index]
                f = Form(**{**row.model_dump(exclude={"index"}), "source_url": it["url"], "published_at": it["published_at"]})
                results[start + row.index] = f
        for j in range(len(chunk)):
            results.setdefault(start + j, None)
    return results
