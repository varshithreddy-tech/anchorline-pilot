"""Gemini via the official google-genai SDK (AI Studio key in GEMINI_API_KEY). JSON output, retry, token + cost logging."""
from __future__ import annotations
import json
import re
import time

from core import config
from core.config import env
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


def generate_json(s, model: str, purpose: str, prompt: str, schema=None, attempts: int = 3):
    """Returns parsed JSON; every call is logged in llm_calls (model, tokens, cost, purpose)."""
    from google.genai import types
    last = None
    for i in range(attempts):
        try:
            cfg = types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1)
            r = client().models.generate_content(model=model, contents=prompt, config=cfg)
            u = r.usage_metadata
            tin = int(getattr(u, "prompt_token_count", 0) or 0)
            tout = int((getattr(u, "candidates_token_count", 0) or 0) + (getattr(u, "thoughts_token_count", 0) or 0))
            if s is not None:
                s.add(LLMCall(model=model, purpose=purpose, tokens_in=tin, tokens_out=tout, cost=cost_of(model, tin, tout),
                              day=now().date().isoformat()))
                s.flush()
            return _extract_json(r.text)
        except Exception as e:  # noqa: BLE001
            last = e
            if "401" in str(e) or "403" in str(e):
                break
            time.sleep(1.0 * (2 ** i))
    raise last
