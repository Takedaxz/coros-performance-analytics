"""AI package — dynamic multi-provider dispatch layer.

Routes requests dynamically across all configured AI backends
(e.g., OpenAI-compatible gateway and Google Gemini Direct) based on
the selected model ID.
"""

import asyncio
import logging
from collections.abc import Iterator
from typing import Any

from openai import APITimeoutError

from src.ai import gemini_client, openai_compat_client
from src.ai.coach_agent import ask_coach_with_tools, ask_coach_with_tools_stream
from src.ai.coach_tools import ToolCallRecord
from src.config import get_settings

logger = logging.getLogger(__name__)

_GEMINI_RATE_LIMIT_TERMS = ("429", "quota", "exhausted", "resource exhausted")


def _user_facing_error(error: Exception) -> str:
    """Map known provider failures to actionable messages without leaking internals."""
    if isinstance(error, APITimeoutError):
        return "The AI provider timed out. Please retry."
    message = str(error).lower()
    if "does not support image" in message or "image input is not supported" in message:
        return (
            "The selected AI model does not support image attachments. "
            "Choose a vision-capable model or remove the image."
        )
    return "Error communicating with AI."


def _can_fallback_to_gemini(
    provider: str, error: Exception, tool_calls: list[ToolCallRecord]
) -> bool:
    """Return whether a clean Gemini request can safely use the configured fallback."""
    return (
        provider == "gemini"
        and not tool_calls
        and any(term in str(error).lower() for term in _GEMINI_RATE_LIMIT_TERMS)
    )


def _openai_compat_ready() -> bool:
    settings = get_settings()
    return settings.openai_compat_enabled and bool(settings.openai_compat_api_key)


def _agentrouter_ready() -> bool:
    settings = get_settings()
    return bool(settings.agentrouter_api_key)


def _gemini_ready() -> bool:
    settings = get_settings()
    return settings.gemini_enabled and bool(settings.gemini_api_key)


def list_provider_models() -> list[dict[str, Any]]:
    """Return provider groups with available models."""
    providers: list[dict[str, Any]] = []

    if _gemini_ready():
        gem_models = gemini_client.list_models()
        providers.append(
            {
                "id": "gemini",
                "name": "Google Gemini",
                "models": [{"id": f"gemini:{m}", "name": m} for m in gem_models],
            }
        )

    if _openai_compat_ready():
        raw_models = openai_compat_client.list_models()
        providers.append(
            {
                "id": "openai_compat",
                "name": "OKMD OpenAI-Compatible",
                "models": [{"id": f"openai_compat:{m}", "name": m} for m in raw_models],
            }
        )

    if _agentrouter_ready():
        raw_models = openai_compat_client.list_models("agentrouter")
        providers.append(
            {
                "id": "agentrouter",
                "name": "AgentRouter",
                "models": [{"id": f"agentrouter:{m}", "name": m} for m in raw_models],
            }
        )

    return providers


def list_models() -> list[str]:
    """Flat list of model IDs for backwards compatibility."""
    flat: list[str] = []
    for provider in list_provider_models():
        for m in provider["models"]:
            flat.append(m["id"])
    return flat


_MODEL_ALIASES: dict[str, str] = {
    "3.5-flash0lite": "gemini-3.5-flash-lite",
    "3.5-flash-lite": "gemini-3.5-flash-lite",
    "3.5-flashlite": "gemini-3.5-flash-lite",
    "gemini-3.5-flash0lite": "gemini-3.5-flash-lite",
    "3.5-flash": "gemini-3.5-flash",
    "3.6-flash": "gemini-3.6-flash",
    "3.7-flash": "gemini-3.7-flash",
    "2.5-flash": "gemini-2.5-flash",
    "2.5-flash-lite": "gemini-2.5-flash-lite",
    "3.1-flash-lite": "gemini-3.1-flash-lite",
}


def resolve_model(model_name: str | None) -> tuple[str, str]:
    """Resolve a raw model_name string into (provider_id, clean_model_name)."""
    settings = get_settings()
    if not model_name:
        if _agentrouter_ready():
            return "agentrouter", openai_compat_client.select_model("agentrouter")
        if _openai_compat_ready():
            return "openai_compat", settings.openai_compat_model
        if _gemini_ready():
            return "gemini", gemini_client.select_model()
        return "agentrouter", openai_compat_client.select_model("agentrouter")

    if model_name.startswith("openai_compat:"):
        raw_name = model_name.split("openai_compat:", 1)[1]
        clean_name = _MODEL_ALIASES.get(raw_name.lower(), raw_name)
        return "openai_compat", clean_name

    if model_name.startswith("agentrouter:"):
        raw_name = model_name.split("agentrouter:", 1)[1]
        return "agentrouter", openai_compat_client.select_model("agentrouter", raw_name)

    if model_name.startswith("gemini:"):
        raw_name = model_name.split("gemini:", 1)[1]
        clean_name = _MODEL_ALIASES.get(raw_name.lower(), raw_name)
        return "gemini", gemini_client.select_model(clean_name)

    if model_name.lower() in _MODEL_ALIASES:
        return "gemini", gemini_client.select_model(_MODEL_ALIASES[model_name.lower()])

    if model_name.startswith("gemini-"):
        return "gemini", gemini_client.select_model(model_name)

    # Legacy / non-prefixed model names: check where the model belongs
    if _openai_compat_ready():
        compat_models = openai_compat_client.list_models()
        if model_name in compat_models:
            return "openai_compat", model_name

    if _agentrouter_ready():
        agentrouter_models = openai_compat_client.list_models("agentrouter")
        if model_name in agentrouter_models:
            return "agentrouter", model_name

    if _gemini_ready():
        gemini_models = gemini_client.list_models()
        if model_name in gemini_models:
            return "gemini", model_name

    # Fallback to active default provider
    if _agentrouter_ready():
        return "agentrouter", openai_compat_client.select_model("agentrouter", model_name)
    if _openai_compat_ready():
        return "openai_compat", model_name
    return "gemini", gemini_client.select_model(model_name)


def ask_coach(
    question: str,
    context: str,
    history: list[dict[str, str]] | None = None,
    model: str | None = None,
    images: list[str] | None = None,
    *,
    user_id: str,
    tool_calls: list[ToolCallRecord],
    event_loop: asyncio.AbstractEventLoop,
) -> str:
    provider, clean_model = resolve_model(model)
    try:
        return ask_coach_with_tools(
            provider, clean_model, question, context, history, user_id, event_loop, tool_calls, images
        )
    except Exception as error:
        if _can_fallback_to_gemini(provider, error, tool_calls):
            try:
                fallback_model = next(
                    (name for name in gemini_client.list_models() if name != clean_model), None
                )
                if fallback_model:
                    logger.warning(
                        "Gemini Coach quota exhausted; retrying with another available model",
                        extra={"model": clean_model, "fallback_model": fallback_model},
                    )
                    return ask_coach_with_tools(
                        provider,
                        fallback_model,
                        question,
                        context,
                        history,
                        user_id,
                        event_loop,
                        tool_calls,
                        images,
                    )
            except Exception:
                logger.exception("Gemini Coach fallback failed")
        logger.exception("AI Coach request failed", extra={"provider": provider})
        return _user_facing_error(error)


def ask_coach_stream(
    question: str,
    context: str,
    history: list[dict[str, str]] | None = None,
    model: str | None = None,
    images: list[str] | None = None,
    *,
    user_id: str,
    tool_calls: list[ToolCallRecord],
    event_loop: asyncio.AbstractEventLoop,
) -> Iterator[str]:
    provider, clean_model = resolve_model(model)
    streamed_text = False
    try:
        for chunk in ask_coach_with_tools_stream(
            provider, clean_model, question, context, history, user_id, event_loop, tool_calls, images
        ):
            streamed_text = True
            yield chunk
    except Exception as error:
        if not streamed_text and _can_fallback_to_gemini(provider, error, tool_calls):
            try:
                fallback_model = next(
                    (name for name in gemini_client.list_models() if name != clean_model), None
                )
                if fallback_model:
                    logger.warning(
                        "Gemini Coach quota exhausted; streaming with another available model",
                        extra={"model": clean_model, "fallback_model": fallback_model},
                    )
                    yield from ask_coach_with_tools_stream(
                        provider,
                        fallback_model,
                        question,
                        context,
                        history,
                        user_id,
                        event_loop,
                        tool_calls,
                        images,
                    )
                    return
            except Exception:
                logger.exception("Gemini Coach streaming fallback failed")
        logger.exception("AI Coach stream failed", extra={"provider": provider})
        yield _user_facing_error(error)


def generate_briefing(context: str, model: str | None = None) -> str:
    provider, clean_model = resolve_model(model)
    if provider == "gemini":
        return gemini_client.generate_briefing(context, model=clean_model)
    return openai_compat_client.generate_briefing(context, provider=provider, model=clean_model)


def generate_postmortem(activity_context: str, model: str | None = None) -> str:
    provider, clean_model = resolve_model(model)
    if provider == "gemini":
        return gemini_client.generate_postmortem(activity_context, model=clean_model)
    return openai_compat_client.generate_postmortem(
        activity_context, model=clean_model, provider=provider
    )


def generate_postmortem_stream(
    activity_context: str, model: str | None = None
) -> Iterator[str]:
    provider, clean_model = resolve_model(model)
    if provider == "gemini":
        yield from gemini_client.generate_postmortem_stream(activity_context, model=clean_model)
        return

    emitted = False
    provider_errors = {
        "Error generating postmortem.",
        "OpenAI-compatible AI is not configured.",
    }
    for chunk in openai_compat_client.generate_postmortem_stream(
        activity_context, model=clean_model, provider=provider
    ):
        if chunk and chunk not in provider_errors:
            emitted = True
            yield chunk

    # Some OpenAI-compatible gateways return provider errors as HTTP 200 JSON,
    # which the SDK exposes as an empty stream. Use the configured Gemini backend
    # so a temporary gateway limit does not leave the workout analysis blank.
    if not emitted and _gemini_ready():
        logger.warning(
            "Postmortem provider returned no content; retrying with Gemini",
            extra={"provider": provider, "model": clean_model},
        )
        yield from gemini_client.generate_postmortem_stream(activity_context)
    elif not emitted:
        yield "Unable to generate postmortem analysis."


__all__ = [
    "ask_coach",
    "ask_coach_stream",
    "generate_briefing",
    "generate_postmortem",
    "generate_postmortem_stream",
    "list_models",
    "list_provider_models",
    "resolve_model",
]
