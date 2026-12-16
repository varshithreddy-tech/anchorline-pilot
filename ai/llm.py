"""Gemini via the official google-genai SDK (AI Studio key in GEMINI_API_KEY). JSON output, retry, token + cost logging."""
from __future__ import annotations
import json
import re
import time

from core import config
from core.config import env
from ai import failures
from storage.models import LLMCall, now

_client = None


def client():
    global _client
    if _client is None:
        from google import genai
        _client = genai.Client(api_key=env("GEMINI_API_KEY"))
    return _client


def model_fast() -> str:
    return env("MODEL_FAST", "gemini-3.5-flash-lite")


def model_judge() -> str:
    return env("MODEL_JUDGE", "gemini-3.8-flash")


def cost_of(model: str, tin: int, tout: int) -> float:
    pin, pout = config.MODEL_PRICES.get(model, (1.25, 10.0))
    return round(tin * pin / 1e6 + tout * pout / 1e6, 6)


def _extract_json(text: str):
    text = re.sub(r"^```(?:json)?|```$", "", (text or "").strip(), flags=re.M).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            return json.loads(m.group(0))
        raise


class LLMError(Exception):
    """A model call that failed after all retries. kind is one of the failure kinds in ai/failures.py."""
    def __init__(self, kind: str, detail: str):
        super().__init__(f"{kind}: {detail}")
        self.kind, self.detail = kind, detail


def _retry_delay(e: Exception, n: int) -> float:
    m = re.search(r"retry(?:Delay)?\D{0,12}(\d+(?:\.\d+)?)\s*s", str(e), re.I)
    return min(float(m.group(1)) + 1, 45) if m else min(4.0 * (2 ** n), 40)


def _check_response(r) -> str:
    """Raise LLMError for blocked / truncated / empty answers, else return the text."""
    fb = getattr(r, "prompt_feedback", None)
    if fb is not None and getattr(fb, "block_reason", None):
        raise LLMError("safety_block", f"prompt blocked: {fb.block_reason}")
    cands = getattr(r, "candidates", None) or []
    if cands:
        fr = str(getattr(cands[0], "finish_reason", "") or "")
        if any(x in fr for x in ("SAFETY", "BLOCKLIST", "PROHIBITED", "SPII", "RECITATION")):
            raise LLMError("safety_block", f"finish_reason={fr}")
        if "MAX_TOKENS" in fr:
            raise LLMError("truncated", "finish_reason=MAX_TOKENS")
    text = getattr(r, "text", None)
    if not text or not text.strip():
        raise LLMError("empty_response", "no text returned")
    return text


def generate_json(s, model: str, purpose: str, prompt: str, schema=None, attempts: int = 5, items: int = 0):
    """Structured-output call. Returns parsed JSON; every call is logged in llm_calls and every failure in llm_failures.
    429 -> back off and retry; invalid JSON -> retry once; truncated -> retry once with a bigger budget;
    safety block / auth -> no retry. Raises LLMError when it gives up."""
    from google.genai import types
    token_budget = 8192
    json_retried = trunc_retried = False
    n429 = 0
    failed_rows: list[dict] = []
    last: LLMError | None = None
    for i in range(attempts):
        raw_text = ""
        try:
            kw = dict(response_mime_type="application/json", temperature=0.0 if json_retried else 0.1, max_output_tokens=token_budget)
            if schema is not None:
                kw["response_schema"] = schema
            r = client().models.generate_content(model=model, contents=prompt, config=types.GenerateContentConfig(**kw))
            u = r.usage_metadata
            tin = int(getattr(u, "prompt_token_count", 0) or 0)
            tout = int((getattr(u, "candidates_token_count", 0) or 0) + (getattr(u, "thoughts_token_count", 0) or 0))
            if s is not None:
                s.add(LLMCall(model=model, purpose=purpose, tokens_in=tin, tokens_out=tout, cost=cost_of(model, tin, tout),
                              day=now().date().isoformat()))
                s.flush()
            raw_text = _check_response(r)
            try:
                data = _extract_json(raw_text)
            except (json.JSONDecodeError, ValueError) as je:
                raise LLMError("invalid_json", str(je)[:300]) from je
            failures.mark_recovered(failed_rows)
            return data
        except Exception as e:  # noqa: BLE001
            kind, detail = (e.kind, e.detail) if isinstance(e, LLMError) else (failures.classify_exception(e), f"{type(e).__name__}: {e}")
            last = LLMError(kind, detail)
            failed_rows.append(failures.record(kind, purpose, model, detail, raw_text, items=items, attempt=i + 1))
            if kind in ("auth", "safety_block"):
                break
            if kind == "rate_limit_429":
                n429 += 1
                time.sleep(_retry_delay(e, n429 - 1))
            elif kind == "invalid_json":
                if json_retried:
                    break
                json_retried = True
            elif kind == "truncated":
                if trunc_retried:
                    break
                trunc_retried = True
                token_budget *= 2
            else:
                time.sleep(1.5 * (2 ** i))
    raise last
