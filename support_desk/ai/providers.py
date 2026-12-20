"""Thin model-provider layer: one method, JSON out, chosen by environment variables.

Structured output:
- anthropic: Messages API with output_config={"format": {"type": "json_schema", "schema": ...}}; the schema
  goes through the SDK's own transform_schema. The reply text is then valid JSON for the schema.
- openai: Responses API with text={"format": {"type": "json_schema", "name": ..., "schema": ..., "strict": True}}.
Sampling parameters (temperature) are not sent: current reasoning-capable models reject non-default values.
SDK imports are lazy so the app runs without them installed. Keys are read from the provider's own variable
and never logged.
Every call has a timeout (SUPPORT_DESK_LLM_TIMEOUT seconds, default 20) and at most one SDK retry, so a slow
or unavailable model cannot hold up intake for long: the ticket is routed on defaults first in any case.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Protocol

DEFAULT_TIMEOUT = 20.0  # seconds per model request; the SDKs' own default is 600
MAX_RETRIES = 1  # SDK retries after a failed request (the SDKs' own default is 2)

DEFAULTS = {
    "anthropic": {"model": "claude-haiku-5-5", "key_env": "ANTHROPIC_API_KEY"},
    "openai": {"model": "gpt-6-luna", "key_env": "OPENAI_API_KEY"},
}


class ModelError(Exception):
    """Any failure of a model call or of its output. The pipeline falls back to the manual path."""


class ModelConfigError(ValueError):
    """The model is configured wrongly (unknown provider, missing key, SDK not installed)."""


class Provider(Protocol):
    name: str
    model: str

    async def complete_json(self, system: str, user: str, schema: dict, max_tokens: int) -> dict: ...


def _parse(text: str) -> dict:
    try:
        data = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise ModelError("The model did not return valid JSON.") from exc
    if not isinstance(data, dict):
        raise ModelError("The model did not return a JSON object.")
    return data


def _fail(exc: Exception) -> ModelError:
    return ModelError(f"Model call failed ({type(exc).__name__}): {str(exc)[:200]}")


class AnthropicProvider:
    name = "anthropic"

    def __init__(
        self, model: str, api_key: str | None = None, client: Any = None, timeout: float = DEFAULT_TIMEOUT
    ):
        self.model = model
        self._transform = None
        if client is None:
            try:
                import anthropic
            except ImportError as exc:
                raise ModelConfigError(
                    "The anthropic package is not installed. Install it with: pip install 'support-desk[anthropic]'"
                ) from exc
            client = anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout, max_retries=MAX_RETRIES)
            self._transform = getattr(anthropic, "transform_schema", None)
        self.client = client

    async def complete_json(self, system: str, user: str, schema: dict, max_tokens: int) -> dict:
        body = self._transform(schema) if self._transform else schema
        try:
            resp = await self.client.messages.create(
                model=self.model,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config={"format": {"type": "json_schema", "schema": body}},
            )
        except Exception as exc:  # SDK errors: status, connection, timeout
            raise _fail(exc) from exc
        stop = getattr(resp, "stop_reason", None)
        if stop == "refusal":
            raise ModelError("The model declined the request.")
        if stop == "max_tokens":
            raise ModelError("The model output was cut off.")
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        return _parse(text)


class OpenAIProvider:
    name = "openai"

    def __init__(
        self, model: str, api_key: str | None = None, client: Any = None, timeout: float = DEFAULT_TIMEOUT
    ):
        self.model = model
        if client is None:
            try:
                import openai
            except ImportError as exc:
                raise ModelConfigError(
                    "The openai package is not installed. Install it with: pip install 'support-desk[openai]'"
                ) from exc
            client = openai.AsyncOpenAI(api_key=api_key, timeout=timeout, max_retries=MAX_RETRIES)
        self.client = client

    async def complete_json(self, system: str, user: str, schema: dict, max_tokens: int) -> dict:
        try:
            resp = await self.client.responses.create(
                model=self.model,
                instructions=system,
                input=user,
                max_output_tokens=max_tokens,
                store=False,
                text={"format": {"type": "json_schema", "name": "result", "schema": schema, "strict": True}},
            )
        except Exception as exc:
            raise _fail(exc) from exc
        for item in getattr(resp, "output", None) or []:
            for part in getattr(item, "content", None) or []:
                if getattr(part, "type", "") == "refusal":
                    raise ModelError("The model declined the request.")
        if getattr(resp, "status", "completed") == "incomplete":
            raise ModelError("The model output was cut off.")
        return _parse(getattr(resp, "output_text", "") or "")


def build_provider(env: Mapping[str, str]) -> Provider | None:
    name = (env.get("SUPPORT_DESK_LLM_PROVIDER") or "").strip().lower()
    if not name:
        return None
    if name not in DEFAULTS:
        raise ModelConfigError(
            f"Unknown SUPPORT_DESK_LLM_PROVIDER '{name}'. Use one of: {', '.join(DEFAULTS)}, or leave it unset."
        )
    cfg = DEFAULTS[name]
    key = (env.get(cfg["key_env"]) or "").strip()
    if not key:
        raise ModelConfigError(f"SUPPORT_DESK_LLM_PROVIDER is '{name}' but {cfg['key_env']} is not set.")
    model = (env.get("SUPPORT_DESK_LLM_MODEL") or "").strip() or cfg["model"]
    cls = AnthropicProvider if name == "anthropic" else OpenAIProvider
    return cls(model=model, api_key=key, timeout=model_timeout(env))


def model_timeout(env: Mapping[str, str]) -> float:
    """SUPPORT_DESK_LLM_TIMEOUT in seconds (default 20, between 1 and 300)."""
    raw = (env.get("SUPPORT_DESK_LLM_TIMEOUT") or "").strip()
    if not raw:
        return DEFAULT_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not 1 <= value <= 300:
        raise ModelConfigError("SUPPORT_DESK_LLM_TIMEOUT must be a number of seconds between 1 and 300.")
    return value


def build_model(env: Mapping[str, str]):
    """Return an LLMModel for the configured provider, or None when no provider is set."""
    provider = build_provider(env)
    if provider is None:
        return None
    from support_desk.ai.llm_model import LLMModel

    return LLMModel(provider)
