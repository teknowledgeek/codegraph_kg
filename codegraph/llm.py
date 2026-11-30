"""LLM providers used for structured extraction and link verification.
Select with LLM_PROVIDER=groq|anthropic (default: groq if GROQ_API_KEY is set, else anthropic)."""
from __future__ import annotations
import json, os, re


def parse_json(text: str) -> dict:
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    return json.loads(text[text.find("{"): text.rfind("}") + 1])


class AnthropicLLM:
    """Structured-output helper: asks for JSON only and retries once on parse failure."""

    def __init__(self, model: str | None = None):
        import anthropic
        self.client = anthropic.Anthropic()                 # reads ANTHROPIC_API_KEY
        self.model = model or os.getenv("ANTHROPIC_MODEL") or os.getenv("RAG_MODEL", "claude-sonnet-5-5")

    def json(self, system: str, user: str, max_tokens: int = 4000) -> dict:
        for attempt in range(2):
            msg = self.client.messages.create(model=self.model, max_tokens=max_tokens, system=system,
                                              messages=[{"role": "user", "content": user + ("\n\nReturn ONLY JSON." if attempt else "")}])
            try:
                return parse_json("".join(b.text for b in msg.content if b.type == "text"))
            except (json.JSONDecodeError, ValueError):
                continue
        raise ValueError("LLM did not return valid JSON")


class GroqLLM:
    """Groq Cloud via its OpenAI-compatible chat API, using JSON-object mode. Set GROQ_API_KEY; override the
    model with GROQ_MODEL (check https://console.groq.com/docs/models for currently available ids)."""

    def __init__(self, model: str | None = None, api_key: str | None = None):
        key = api_key or os.getenv("GROQ_API_KEY")
        if not key:
            raise RuntimeError("GROQ_API_KEY is not set (put it in .env or the environment)")
        from groq import Groq
        self.client = Groq(api_key=key)
        self.model = model or os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")

    def json(self, system: str, user: str, max_tokens: int = 4000) -> dict:
        for attempt in range(2):
            r = self.client.chat.completions.create(
                model=self.model, temperature=0, max_tokens=max_tokens, response_format={"type": "json_object"},
                messages=[{"role": "system", "content": system + "\nRespond with a single valid JSON object only."},
                          {"role": "user", "content": user}])
            try:
                return parse_json(r.choices[0].message.content or "")
            except (json.JSONDecodeError, ValueError):
                continue
        raise ValueError("Groq did not return valid JSON")


def make_llm(provider: str | None = None):
    provider = (provider or os.getenv("LLM_PROVIDER") or ("groq" if os.getenv("GROQ_API_KEY") else "anthropic")).lower()
    if provider == "groq":
        return GroqLLM()
    if provider == "anthropic":
        return AnthropicLLM()
    raise ValueError(f"Unknown LLM_PROVIDER '{provider}' (use groq or anthropic)")
