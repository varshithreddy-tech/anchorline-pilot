"""AI reads news into the qualification form; code computes score and decides (core/rules.py)."""
from __future__ import annotations
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from ai import failures, llm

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
    previously_announced: bool = False      # completion / closing / approval of a deal or event announced earlier, or a repeat
    terms_changed: bool = False             # ... but the terms are different from what was announced before
    is_takeover_target: bool = False        # this company is the TARGET of an offer
    offer_is_cash: bool = False
    offer_price_per_share: float = 0.0      # cash offer price per share, 0 if not stated
    contract_value_usd: float = 0.0         # $ value of a contract / purchase agreement / order, 0 if none or not stated


class _Out(BaseModel):
    """What we ask Gemini to return (response schema: every field required, no defaults)."""
    index: int
    ticker: str
    event_type: Literal["earnings_beat", "earnings_miss", "guidance_raise", "guidance_cut", "large_contract",
                        "regulatory_approval", "regulatory_rejection", "acquisition_target", "buyback",
                        "insider_buying", "partnership", "other"]
    is_new_information: bool
    is_fact_not_opinion: bool
    direction: Literal["positive", "negative", "neutral"]
    materiality: int
    reason: str
    violates_constraints: bool
    constraint_note: str
    previously_announced: bool
    terms_changed: bool
    is_takeover_target: bool
    offer_is_cash: bool
    offer_price_per_share: float
    contract_value_usd: float


class _Batch(BaseModel):
    results: list[_Out]


class _Row(BaseModel):
    """Tolerant reader: the model sometimes sends null for text fields; that must not discard a good answer."""
    index: int
    ticker: str = ""
    event_type: str = "other"
    is_new_information: bool
    is_fact_not_opinion: bool
    direction: Literal["positive", "negative", "neutral"]
    materiality: int
    reason: str | None = ""
    violates_constraints: bool | None = False
    constraint_note: str | None = ""
    previously_announced: bool | None = False
    terms_changed: bool | None = False
    is_takeover_target: bool | None = False
    offer_is_cash: bool | None = False
    offer_price_per_share: float | None = 0.0
    contract_value_usd: float | None = 0.0


class AIFailure:
    """Returned in place of a Form when an item could not be scored; becomes decision AI_ERROR with this reason."""
    def __init__(self, kind: str, detail: str):
        self.kind, self.detail = kind, detail

    def __str__(self):
        return f"{self.kind}: {self.detail}"[:300]


class _Keep(BaseModel):
    keep: list[int]


def prompt(name: str) -> str:
    return (PROMPTS / name).read_text(encoding="utf-8")


def headline_filter(s, items: list[dict]) -> list[int]:
    """Fast model: which headlines deserve a closer look. items: {title, ticker, source}."""
    if not items:
        return []
    lines = "\n".join(f"{i}. [{x['ticker']}] ({x['source']}) {x['title'][:200]}" for i, x in enumerate(items))
    out = llm.generate_json(s, llm.model_fast(), "headline_filter", prompt("filter.txt") + "\n\nITEMS:\n" + lines, schema=_Keep, items=len(items))
    try:
        keep = _Keep.model_validate(out).keep
    except ValidationError:
        keep = list(range(len(items)))
    return [i for i in keep if 0 <= i < len(items)]


def _body(chunk: list[dict]) -> str:
    out = []
    for j, x in enumerate(chunk):
        out.append(f"### ITEM {j}\nticker: {x['ticker']} ({x.get('company', '')})\nsource: {x['source']}\npublished: {x['published_at']}\n"
                   f"market cap: {('$%.2f billion' % (x['market_cap'] / 1e9)) if x.get('market_cap') else 'unknown'}\nurl: {x['url']}\nheadline: {x['title']}\nsummary: {x.get('summary', '')[:1200]}\ntext: {x.get('text', '')[:3000]}")
    return "\n\n".join(out)


def _call(s, head: str, chunk: list[dict]) -> dict[int, Form]:
    """One structured call for chunk. Returns {local index: Form}; items the model skipped or garbled are simply absent."""
    out = llm.generate_json(s, llm.model_judge(), "qualify_judge", head + "\n\n" + _body(chunk), schema=_Batch, items=len(chunk))
    rows = out.get("results", []) if isinstance(out, dict) else (out if isinstance(out, list) else [])
    got: dict[int, Form] = {}
    for r in rows:
        try:
            row = _Row.model_validate(r)
            if row.index not in range(len(chunk)) or row.index in got:
                continue
            it = chunk[row.index]
            d = row.model_dump(exclude={"index"})
            d.update(reason=d["reason"] or "", constraint_note=d["constraint_note"] or "", violates_constraints=bool(d["violates_constraints"]),
                     previously_announced=bool(d["previously_announced"]), terms_changed=bool(d["terms_changed"]),
                     is_takeover_target=bool(d["is_takeover_target"]), offer_is_cash=bool(d["offer_is_cash"]),
                     offer_price_per_share=max(0.0, float(d["offer_price_per_share"] or 0)),
                     contract_value_usd=max(0.0, float(d["contract_value_usd"] or 0)),
                     materiality=min(5, max(1, d["materiality"])), source_url=it["url"], published_at=it["published_at"],
                     event_type=d["event_type"] if d["event_type"] in EVENT_TYPES else "other", ticker=d["ticker"] or it["ticker"])
            got[row.index] = Form(**d)
        except (ValidationError, TypeError, ValueError) as ve:
            failures.record("invalid_row", "qualify_judge", llm.model_judge(), str(ve)[:600], str(r)[:1500])
    if len(got) < len(chunk):
        failures.record("missing_rows", "qualify_judge", llm.model_judge(), f"asked {len(chunk)}, usable {len(got)}", str(out)[:3000], items=len(chunk))
    return got


BATCH = 3


def judge(s, items: list[dict], settings: dict) -> dict[int, "Form | AIFailure"]:
    """Stronger model fills the form for shortlisted items. Small batches; anything missing is re-asked one item at a time;
    an item that still fails comes back as AIFailure (decision AI_ERROR) - never silently dropped.
    items: {title, summary, text, ticker, company, url, published_at, source}."""
    if not items:
        return {}
    cons = settings.get("free_text_constraints") or []
    head = prompt("qualify.txt").replace("{constraints}", "\n".join(f"- {c}" for c in cons) or "- (none)") \
        .replace("{banned_sectors}", ", ".join(settings.get("banned_sectors") or []) or "none") \
        .replace("{banned_tickers}", ", ".join(settings.get("banned_tickers") or []) or "none")
    try:
        from core import feedback as _fb
        head += _fb.lessons_text(s)
    except Exception:  # noqa: BLE001
        pass
    results: dict[int, Form | AIFailure] = {}
    for start in range(0, len(items), BATCH):
        chunk = items[start:start + BATCH]
        got: dict[int, Form] = {}
        reason = AIFailure("missing_rows", "model returned no usable answer for this item")
        try:
            got = _call(s, head, chunk)
        except llm.LLMError as e:
            reason = AIFailure(e.kind, e.detail)
            if e.kind in ("auth", "safety_block") and len(chunk) == 1:
                got = {}
        for j, x in enumerate(chunk):
            if j in got:
                results[start + j] = got[j]
                continue
            if len(chunk) > 1 or reason.kind not in ("auth",):      # re-ask this item alone
                try:
                    single = _call(s, head, [x])
                    if 0 in single:
                        results[start + j] = single[0]
                        continue
                except llm.LLMError as e:
                    reason = AIFailure(e.kind, e.detail)
            results[start + j] = reason
    return results
