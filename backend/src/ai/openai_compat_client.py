"""OpenAI-compatible AI client.

Mirrors the public surface of gemini_client so the rest of the codebase
can swap backends purely through environment variables.

Compatible with any server that implements the OpenAI Chat Completions API,
e.g. the KKU OKMD gateway, vLLM, LM Studio, Ollama (OpenAI-compat mode), etc.
"""

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from time import monotonic
from typing import TYPE_CHECKING, cast

from openai import OpenAI

if TYPE_CHECKING:
    from openai.types.responses import ResponseInputParam

from src.ai.prompts import COACH_SYSTEM_PROMPT, POSTMORTEM_PROMPT, WEEKLY_BRIEFING_PROMPT
from src.config import get_settings

logger = logging.getLogger(__name__)
_MODEL_CACHE_SECONDS = 300


class ModelDiscoveryError(RuntimeError):
    """The provider did not supply an available model list."""


@dataclass(frozen=True)
class _ProviderConfig:
    enabled: bool
    api_key: str
    base_url: str
    model: str
    headers: dict[str, str] | None = None


def provider_config(provider: str) -> _ProviderConfig:
    """Return credentials and request metadata for an OpenAI-compatible provider."""
    current_settings = get_settings()
    if provider == "agentrouter":
        return _ProviderConfig(
            enabled=bool(current_settings.agentrouter_api_key),
            api_key=current_settings.agentrouter_api_key,
            base_url=current_settings.agentrouter_base_url,
            model="",
            headers={
                "Originator": "codex_cli_rs",
                "User-Agent": "codex_cli_rs/0.101.0 (Mac OS 26.0.1; arm64) Apple_Terminal/464",
                "Version": "0.101.0",
                "HTTP-Referer": "https://github.com/Takedaxz/coros-performance-analytics",
                "X-Title": "coros-core",
            },
        )
    return _ProviderConfig(
        enabled=current_settings.openai_compat_enabled,
        api_key=current_settings.openai_compat_api_key,
        base_url=current_settings.openai_compat_base_url,
        model=current_settings.openai_compat_model,
    )


def _get_client(provider: str = "openai_compat") -> OpenAI | None:
    """Return an initialised OpenAI-compat client, or None if not configured."""
    config = provider_config(provider)
    if not config.enabled or not config.api_key:
        return None
    return OpenAI(
        api_key=config.api_key,
        base_url=config.base_url,
        default_headers=config.headers,
    )


@lru_cache(maxsize=1)
def _discover_models(_cache_bucket: int, provider: str = "openai_compat") -> tuple[str, ...]:
    config = provider_config(provider)
    client = _get_client() if provider == "openai_compat" else _get_client(provider)
    if not client:
        if provider == "agentrouter":
            raise ModelDiscoveryError("AgentRouter is not configured.")
        return (config.model,)
    try:
        models = tuple(sorted(model.id for model in client.models.list().data))
    except Exception as exc:
        logger.exception("OpenAI-compatible model discovery failed")
        if provider == "agentrouter":
            raise ModelDiscoveryError("Unable to load AgentRouter models.") from exc
        return (config.model,)
    if provider == "agentrouter":
        if not models:
            raise ModelDiscoveryError("AgentRouter returned no available models.")
        return models
    return models or (config.model,)


def list_models(provider: str = "openai_compat") -> list[str]:
    """Return discovered model IDs with a five-minute in-process cache."""
    cache_bucket = int(monotonic() // _MODEL_CACHE_SECONDS)
    if provider == "openai_compat":
        return list(_discover_models(cache_bucket))
    return list(_discover_models(cache_bucket, provider))


def select_model(provider: str, model: str | None = None) -> str:
    """Choose AgentRouter models only from the provider's discovered list."""
    if provider != "agentrouter":
        return model or provider_config(provider).model
    models = list_models(provider)
    if model and model not in models:
        raise ValueError("Model is not available from AgentRouter.")
    return model or models[0]


def uses_responses_api(provider: str, model: str) -> bool:
    """AgentRouter serves GPT models through the Responses API."""
    return provider == "agentrouter" and model.startswith("gpt-")


def _response_text(client: OpenAI, model: str, messages: list[dict[str, str]]) -> str:
    response = client.responses.create(
        model=model, input=cast("ResponseInputParam", messages), store=False
    )
    if response.status != "completed":
        raise RuntimeError(f"AgentRouter response did not complete: {response.status}")
    return response.output_text


def _response_stream(client: OpenAI, model: str, messages: list[dict[str, str]]) -> Iterator[str]:
    completed = False
    thinking_open = False
    try:
        with client.responses.create(
            model=model,
            input=cast("ResponseInputParam", messages),
            reasoning={"summary": "auto"},
            store=False,
            stream=True,
        ) as stream:
            for event in stream:
                if event.type == "response.reasoning_summary_text.delta" and event.delta:
                    yield ("" if thinking_open else "<think>") + event.delta
                    thinking_open = True
                elif event.type == "response.output_text.delta" and event.delta:
                    yield ("</think>\n" if thinking_open else "") + event.delta
                    thinking_open = False
                elif event.type == "response.completed":
                    completed = True
                elif event.type in ("response.failed", "response.incomplete", "error"):
                    raise RuntimeError(f"AgentRouter response failed: {event.type}")
    except Exception:
        if thinking_open:
            yield "</think>\n"
        raise
    if thinking_open:
        yield "</think>\n"
    if not completed:
        raise RuntimeError("AgentRouter response stream ended before completion.")


def _build_history_messages(history: list[dict[str, str]]) -> list[dict[str, str]]:
    """Convert up to six recent conversation turns to OpenAI message format."""
    messages: list[dict[str, str]] = []
    for msg in history[-12:]:
        role = "user" if msg["role"] == "user" else "assistant"
        messages.append({"role": role, "content": msg["content"]})
    return messages


# ---------------------------------------------------------------------------
# Public API  (matches gemini_client signatures exactly)
# ---------------------------------------------------------------------------


def ask_coach(
    question: str,
    context: str,
    history: list[dict] | None = None,
    provider: str = "openai_compat",
    model: str | None = None,
) -> str:
    """Ask the AI coach a question (non-streaming)."""
    client = _get_client() if provider == "openai_compat" else _get_client(provider)
    if not client:
        return "OpenAI-compatible AI is not configured."

    messages: list[dict[str, str]] = [{"role": "system", "content": COACH_SYSTEM_PROMPT}]
    messages += _build_history_messages(history or [])
    messages.append({"role": "user", "content": f"{context}\n\nAthlete Question:\n{question}"})

    try:
        target_model = select_model(provider, model)
        if uses_responses_api(provider, target_model):
            return _response_text(client, target_model, messages) or "No response from AI."
        response = client.chat.completions.create(
            model=target_model,
            messages=messages,  # type: ignore[arg-type]
            stream=False,
        )
        return response.choices[0].message.content or "No response from AI."
    except Exception:
        logger.exception("OpenAI-compat ask_coach failed")
        return "Error communicating with AI."


def ask_coach_stream(
    question: str,
    context: str,
    history: list[dict[str, str]] | None = None,
    model: str | None = None,
    provider: str = "openai_compat",
) -> Iterator[str]:
    """Stream the AI coach response chunk by chunk."""
    client = _get_client() if provider == "openai_compat" else _get_client(provider)
    if not client:
        yield "OpenAI-compatible AI is not configured."
        return

    messages: list[dict[str, str]] = [{"role": "system", "content": COACH_SYSTEM_PROMPT}]
    messages += _build_history_messages(history or [])
    messages.append({"role": "user", "content": f"{context}\n\nAthlete Question:\n{question}"})

    try:
        target_model = select_model(provider, model)
        if uses_responses_api(provider, target_model):
            yield from _response_stream(client, target_model, messages)
            return
        stream = client.chat.completions.create(
            model=target_model,
            messages=messages,  # type: ignore[arg-type]
            stream=True,
        )
        in_thinking = False
        for chunk in stream:
            if not chunk.choices:
                continue
            delta_obj = chunk.choices[0].delta
            reasoning = getattr(delta_obj, "reasoning_content", None)
            content = delta_obj.content

            if reasoning:
                if not in_thinking:
                    yield "<think>"
                    in_thinking = True
                yield reasoning
            elif content:
                if in_thinking:
                    yield "</think>\n"
                    in_thinking = False
                yield content
        if in_thinking:
            yield "</think>\n"
    except Exception:
        logger.exception("OpenAI-compat ask_coach_stream failed")
        yield "Error communicating with AI."


def generate_briefing(
    context: str, provider: str = "openai_compat", model: str | None = None
) -> str:
    """Generate a weekly briefing (non-streaming)."""
    client = _get_client() if provider == "openai_compat" else _get_client(provider)
    if not client:
        return "OpenAI-compatible AI is not configured."

    messages: list[dict[str, str]] = [
        {"role": "system", "content": WEEKLY_BRIEFING_PROMPT},
        {"role": "user", "content": context},
    ]

    try:
        target_model = select_model(provider, model)
        if uses_responses_api(provider, target_model):
            return _response_text(client, target_model, messages) or "Failed to generate briefing."
        response = client.chat.completions.create(
            model=target_model,
            messages=messages,  # type: ignore[arg-type]
            stream=False,
        )
        return response.choices[0].message.content or "Failed to generate briefing."
    except Exception as exc:
        logger.exception("OpenAI-compat generate_briefing failed")
        return f"Error: {exc}"


def generate_postmortem(
    activity_context: str,
    model: str | None = None,
    provider: str = "openai_compat",
) -> str:
    """Generate a postmortem analysis for a specific activity."""
    client = _get_client() if provider == "openai_compat" else _get_client(provider)
    if not client:
        return "OpenAI-compatible AI is not configured."

    target_model = select_model(provider, model)
    messages: list[dict[str, str]] = [
        {"role": "system", "content": POSTMORTEM_PROMPT},
        {"role": "user", "content": f"Activity Details:\n{activity_context}"},
    ]

    try:
        if uses_responses_api(provider, target_model):
            return (
                _response_text(client, target_model, messages) or "Failed to generate postmortem."
            )
        response = client.chat.completions.create(
            model=target_model,
            messages=messages,  # type: ignore[arg-type]
            stream=False,
        )
        return response.choices[0].message.content or "Failed to generate postmortem."
    except Exception as exc:
        logger.exception("OpenAI-compat generate_postmortem failed")
        return f"Error: {exc}"


def generate_postmortem_stream(
    activity_context: str,
    model: str | None = None,
    provider: str = "openai_compat",
) -> Iterator[str]:
    """Stream a postmortem analysis chunk by chunk."""
    client = _get_client() if provider == "openai_compat" else _get_client(provider)
    if not client:
        yield "OpenAI-compatible AI is not configured."
        return

    target_model = select_model(provider, model)
    messages: list[dict[str, str]] = [
        {"role": "system", "content": POSTMORTEM_PROMPT},
        {"role": "user", "content": f"Activity Details:\n{activity_context}"},
    ]

    try:
        if uses_responses_api(provider, target_model):
            yield from _response_stream(client, target_model, messages)
            return
        stream = client.chat.completions.create(
            model=target_model,
            messages=messages,  # type: ignore[arg-type]
            stream=True,
        )
        for chunk in stream:
            delta = chunk.choices[0].delta.content
            if delta:
                yield delta
    except Exception:
        logger.exception("OpenAI-compat generate_postmortem_stream failed")
        yield "Error generating postmortem."
