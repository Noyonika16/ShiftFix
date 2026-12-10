"""Thin OpenAI-compatible chat client (Groq or OpenRouter) + robust JSON extraction.

Config via env (.env or Streamlit secrets):
  GROQ_API_KEY          -> uses Groq's free tier (https://api.groq.com/openai/v1)
  OPENROUTER_API_KEY    -> uses OpenRouter
  LLM_PROVIDER          -> force "groq" or "openrouter" if both keys are set
  LLM_MODEL             -> model id (default openai/gpt-oss-120b, available on both)
  LLM_REASONING_EFFORT  -> low | medium | high for reasoning models (default: low on Groq)
  LLM_BASE_URL + LLM_API_KEY -> any other OpenAI-compatible endpoint
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from typing import Optional, Protocol

PROVIDERS = {
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
}
RETRY_STATUSES = {429, 500, 502, 503, 504}


class ChatClient(Protocol):
    model: str

    def chat(self, messages: list[dict], json_mode: bool = True) -> str: ...


def resolve_provider() -> tuple[str, Optional[str], Optional[str]]:
    """Returns (provider_name, base_url, api_key) from the environment."""
    name = (os.getenv("LLM_PROVIDER") or "").strip().lower()
    if not name:
        if os.getenv("LLM_BASE_URL") and os.getenv("LLM_API_KEY"):
            name = "custom"
        elif os.getenv("GROQ_API_KEY"):
            name = "groq"
        elif os.getenv("OPENROUTER_API_KEY"):
            name = "openrouter"
        else:
            name = "openrouter"
    base, key_env = PROVIDERS.get(name, (None, None))
    base = os.getenv("LLM_BASE_URL") or base
    key = os.getenv("LLM_API_KEY") or (os.getenv(key_env) if key_env else None)
    return name, base, key


def has_llm_key() -> bool:
    return bool(resolve_provider()[2])


class LLMClient:
    def __init__(self, model: Optional[str] = None, max_retries: int = 6, verbose: bool = True):
        from openai import OpenAI

        self.provider, base, key = resolve_provider()
        if not key or not base:
            raise RuntimeError("No LLM API key: set GROQ_API_KEY (free) or OPENROUTER_API_KEY in .env.")
        self.model = model or os.getenv("LLM_MODEL", "openai/gpt-oss-120b")
        self.effort = os.getenv("LLM_REASONING_EFFORT") or ("low" if self.provider == "groq" else None)
        self.max_retries, self.verbose = max_retries, verbose
        # We do our own backoff (longer waits, honours Retry-After), so the SDK shouldn't retry too.
        self._client = OpenAI(base_url=base, api_key=key, timeout=90, max_retries=0)
        self._json_ok = True
        self._effort_ok = self.effort is not None

    def _extra(self) -> Optional[dict]:
        if not (self._effort_ok and self.effort):
            return None
        if self.provider == "openrouter":
            return {"reasoning": {"effort": self.effort}}
        return {"reasoning_effort": self.effort}

    def _create(self, kw: dict):
        delay = 5.0
        for attempt in range(self.max_retries + 1):
            try:
                return self._client.chat.completions.create(**kw)
            except Exception as e:
                status = getattr(e, "status_code", None)
                if status not in RETRY_STATUSES or attempt == self.max_retries:
                    raise
                wait = delay
                headers = getattr(getattr(e, "response", None), "headers", None) or {}
                try:
                    wait = float(headers.get("retry-after", delay))
                except (TypeError, ValueError):
                    pass
                wait = max(1.0, min(wait, 60.0))
                if self.verbose:
                    print(f"  [{self.provider}] {status}: waiting {wait:.0f}s before retry "
                          f"{attempt + 1}/{self.max_retries}", file=sys.stderr)
                time.sleep(wait)
                delay = min(delay * 2, 60.0)

    def chat(self, messages: list[dict], json_mode: bool = True) -> str:
        kw = {"model": self.model, "messages": messages, "temperature": 0}
        if json_mode and self._json_ok:
            kw["response_format"] = {"type": "json_object"}
        extra = self._extra()
        if extra:
            kw["extra_body"] = extra
        try:
            resp = self._create(kw)
        except Exception as e:
            # Some providers reject optional params: drop them once and retry.
            if getattr(e, "status_code", None) == 400 and ("response_format" in kw or "extra_body" in kw):
                if "extra_body" in kw and "reason" in str(e).lower():
                    self._effort_ok = False
                    kw.pop("extra_body")
                else:
                    self._json_ok = False
                    kw.pop("response_format", None)
                resp = self._create(kw)
            else:
                raise
        return resp.choices[0].message.content or ""


OpenRouterClient = LLMClient  # backwards-compatible name


def friendly_error(e: Exception) -> str:
    """Turn provider errors into a sentence a person can act on."""
    status = getattr(e, "status_code", None)
    msg = str(e)
    if status == 401:
        return "The API key was rejected (401). Check the key in .env: no quotes, no spaces."
    if status == 402:
        return ("Out of credit on this provider (402). Switch to Groq's free tier (GROQ_API_KEY in .env), "
                "or turn on offline demo mode in the sidebar.")
    if status == 429:
        return ("Free-tier rate limit reached (429), even after waiting. Try again in a minute; if it keeps "
                "happening, the daily limit is used up, so turn on offline demo mode.")
    if status == 413:
        return "The request was too large for this model's free-tier limit (413)."
    return f"LLM call failed: {msg[:300]}"


def extract_json(text: str) -> dict:
    """Pull the first JSON object out of a model reply (handles ```json fences and chatter)."""
    t = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", t, re.S)
    if fence:
        t = fence.group(1)
    else:
        a, b = t.find("{"), t.rfind("}")
        if a == -1 or b == -1:
            raise ValueError("no JSON object in model output")
        t = t[a:b + 1]
    return json.loads(t)


class Timer:
    def __enter__(self):
        self.t = time.time()
        return self

    def __exit__(self, *a):
        self.ms = int((time.time() - self.t) * 1000)
