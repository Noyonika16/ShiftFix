import hashlib
import json
import os
import re
import time

from openai import OpenAI

PROVIDERS = {
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
}
ANSWERS = {}
DEFAULT_MODEL = "openai/gpt-oss-120b"
RETRY_STATUSES = {429, 500, 502, 503, 504}


def available_providers():
    found = []
    custom_url, custom_key = os.getenv("LLM_BASE_URL"), os.getenv("LLM_API_KEY")
    if custom_url and custom_key:
        found.append(("custom", custom_url, custom_key))
    for name, (url, key_name) in PROVIDERS.items():
        if os.getenv(key_name):
            found.append((name, url, os.getenv(key_name)))

    wanted = (os.getenv("LLM_PROVIDER") or "").strip().lower()
    found.sort(key=lambda provider: provider[0] != wanted)
    return found


def resolve_provider():
    providers = available_providers()
    return providers[0] if providers else ("openrouter", None, None)


def has_llm_key():
    return bool(available_providers())


class LLMClient:
    def __init__(self, model=None, max_retries=6, provider=None):
        self.provider, url, key = provider or resolve_provider()
        if not key:
            raise RuntimeError("No LLM API key: set GROQ_API_KEY (free) or OPENROUTER_API_KEY in .env.")
        self.model = model or os.getenv("LLM_MODEL", DEFAULT_MODEL)
        self.effort = os.getenv("LLM_REASONING_EFFORT") or ("low" if self.provider == "groq" else None)
        self.max_retries = max_retries
        self._client = OpenAI(base_url=url, api_key=key, timeout=60, max_retries=0)
        self.formats = ["strict", "json", "plain"]
        self.waited = 0.0
        self.tokens_in = 0
        self.tokens_out = 0

    def send(self, settings):
        delay = 5.0
        for attempt in range(self.max_retries + 1):
            try:
                reply = self._client.chat.completions.create(**settings)
                usage = getattr(reply, "usage", None)
                if usage:
                    self.tokens_in += usage.prompt_tokens or 0
                    self.tokens_out += usage.completion_tokens or 0
                return reply
            except Exception as error:
                status = getattr(error, "status_code", None)
                if status not in RETRY_STATUSES or attempt == self.max_retries:
                    raise
                wait = retry_after(error, delay)
                self.waited += wait
                time.sleep(wait)
                delay = min(delay * 2, 60.0)

    def effort_setting(self):
        if not self.effort:
            return {}
        if self.provider == "openrouter":
            return {"extra_body": {"reasoning": {"effort": self.effort}}}
        return {"extra_body": {"reasoning_effort": self.effort}}

    def chat(self, messages, schema=None):
        while True:
            settings = {"model": self.model, "messages": messages, "temperature": 0}
            settings.update(self.effort_setting())
            style = self.formats[0]
            if style == "strict" and schema is None:
                style = "json"
            if style == "strict":
                settings["response_format"] = {"type": "json_schema", "json_schema": {
                    "name": "requests", "strict": True, "schema": schema}}
            elif style == "json":
                settings["response_format"] = {"type": "json_object"}

            try:
                reply = self.send(settings)
                return reply.choices[0].message.content or ""
            except Exception as error:
                if getattr(error, "status_code", None) != 400:
                    raise
                if self.effort and "reason" in str(error).lower():
                    self.effort = None
                elif style != "plain":
                    self.formats = self.formats[self.formats.index(style) + 1:]
                else:
                    raise

    def chat_tools(self, messages, tools):
        settings = {"model": self.model, "messages": messages, "tools": tools, "temperature": 0}
        settings.update(self.effort_setting())
        return self.send(settings).choices[0].message


class SafeClient:
    def __init__(self, model=None, max_retries=2):
        self.clients = [LLMClient(model, max_retries, provider) for provider in available_providers()]
        if not self.clients:
            raise RuntimeError("No LLM API key: set GROQ_API_KEY (free) or OPENROUTER_API_KEY in .env.")
        self.model = self.clients[0].model
        self.provider = self.clients[0].provider

    def try_each(self, action):
        last_error = None
        for client in self.clients:
            try:
                answer = action(client)
                self.provider = client.provider
                return answer
            except Exception as error:
                last_error = error
        raise last_error

    def chat(self, messages, schema=None):
        text = json.dumps([self.model, messages], sort_keys=True)
        key = hashlib.sha256(text.encode()).hexdigest()
        if key not in ANSWERS:
            answer = self.try_each(lambda client: client.chat(messages, schema))
            if len(ANSWERS) >= 500:
                ANSWERS.clear()
            ANSWERS[key] = answer
        return ANSWERS[key]

    def chat_tools(self, messages, tools):
        return self.try_each(lambda client: client.chat_tools(messages, tools))


def retry_after(error, default):
    headers = getattr(getattr(error, "response", None), "headers", None) or {}
    try:
        wait = float(headers.get("retry-after", default))
    except (TypeError, ValueError):
        wait = default
    return max(1.0, min(wait, 60.0))


def strict_schema(model):
    def clean(node):
        if isinstance(node, list):
            return [clean(item) for item in node]
        if not isinstance(node, dict):
            return node
        out = {}
        for key, value in node.items():
            if key in ("default", "discriminator", "title"):
                continue
            if key == "oneOf":
                out["anyOf"] = clean(value)
            elif key == "const":
                out["enum"] = [value]
            elif key in ("properties", "$defs"):
                out[key] = {name: clean(item) for name, item in value.items()}
            else:
                out[key] = clean(value)
        if "properties" in out:
            out["required"] = list(out["properties"])
            out["additionalProperties"] = False
        return out
    return clean(model.model_json_schema())


def friendly_error(error):
    status = getattr(error, "status_code", None)
    messages = {
        401: "The API key was rejected (401). Check the key in .env: no quotes, no spaces.",
        402: "Out of credit on this provider (402). Switch to Groq's free tier (GROQ_API_KEY in .env).",
        413: "The request was too large for this model's free-tier limit (413).",
        429: "The AI service is busy (429), even after waiting. Try again in a minute.",
    }
    return messages.get(status, f"LLM call failed: {str(error)[:300]}")


def extract_json(text):
    text = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fenced:
        return json.loads(fenced.group(1))
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object in model output")
    return json.loads(text[start:end + 1])


class Timer:
    def __enter__(self):
        self.start = time.time()
        self.ms = 0
        return self

    def __exit__(self, *args):
        self.ms = int((time.time() - self.start) * 1000)
