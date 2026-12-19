"""AI package — dynamic multi-provider dispatch layer.

Routes requests dynamically across all configured AI backends
(e.g., OpenAI-compatible gateway and Google Gemini Direct) based on
the selected model ID.
"""

import asyncio
import logging
from collections.abc import Callable, Iterator
from functools import partial
from typing import TypedDict

from openai import APIConnectionError, APIStatusError, APITimeoutError

from src.ai import gemini_client, openai_compat_client
from src.ai.coach_agent import ask_coach_with_tools, ask_coach_with_tools_stream
from src.ai.coach_tools import ToolCallRecord
from src.ai.openai_compat_client import ModelDiscoveryError
from src.config import get_settings

logger = logging.getLogger(__name__)

_GEMINI_RATE_LIMIT_TERMS = ("429", "quota", "exhausted", "resource exhausted")


def _user_facing_error(error: Exception) -> str:
    """Map known provider failures to actionable messages without leaking internals."""
    if isinstance(error, APITimeoutError):
        return "The AI provider timed out. Please retry."
    if isinstance(error, APIConnectionError) or (
        isinstance(error, APIStatusError) and error.status_code in (502, 503, 504)
    ):
        return "The selected AI provider is unavailable. Choose another model or try again."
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


class ProviderModel(TypedDict):
    id: str
    name: str


class ProviderModels(TypedDict):
    id: str
    name: str
    models: list[ProviderModel]


MODEL_PROVIDER_PRIORITY = ("gemini", "agentrouter", "openai_compat")


def model_catalogs() -> dict[str, tuple[str, Callable[[], list[str]]]]:
    """Return the enabled providers and their model loaders."""
    catalogs: dict[str, tuple[str, Callable[[], list[str]]]] = {}
    if _gemini_ready():
        catalogs["gemini"] = ("Google Gemini", gemini_client.list_models)
    if _openai_compat_ready():
        catalogs["openai_compat"] = ("OKMD OpenAI-Compatible", openai_compat_client.list_models)
    if _agentrouter_ready():
        catalogs["agentrouter"] = (
            "AgentRouter",
            partial(openai_compat_client.list_models, "agentrouter"),
        )
    return catalogs


def default_provider_model(provider: str, names: list[str]) -> str:
    """Choose a default from the provider's successful discovery result."""
    if provider == "gemini":
        return gemini_client.default_model(names)
    if provider == "openai_compat":
        configured = get_settings().openai_compat_model
        if configured in names:
            return configured
    return names[0]


async def list_provider_models(provider: str | None = None) -> list[ProviderModels]:
    """Discover enabled providers independently and return the successful catalogs."""
    catalogs = model_catalogs()
    if provider is not None:
        if provider not in catalogs:
            return []
        catalogs = {provider: catalogs[provider]}

    results = await asyncio.gather(
        *(asyncio.to_thread(load) for _, load in catalogs.values()),
        return_exceptions=True,
    )
    providers: list[ProviderModels] = []
    failures: list[ModelDiscoveryError] = []
    for (provider_id, (name, _)), result in zip(catalogs.items(), results, strict=True):
        if isinstance(result, ModelDiscoveryError):
            failures.append(result)
            continue
        if isinstance(result, BaseException):
            raise result
        providers.append(
            {
                "id": provider_id,
                "name": name,
                "models": [{"id": f"{provider_id}:{model}", "name": model} for model in result],
            }
        )
    if not providers and failures:
        raise failures[0]
    return providers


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
    if not model_name:
        catalogs = model_catalogs()
        last_error: ModelDiscoveryError | None = None
        for provider in MODEL_PROVIDER_PRIORITY:
            if provider in catalogs:
                try:
                    names = catalogs[provider][1]()
                    return provider, default_provider_model(provider, names)
                except ModelDiscoveryError as error:
                    last_error = error
        if last_error:
            raise last_error
        raise ModelDiscoveryError("No AI provider is configured.")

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

    # Legacy names without a provider prefix are matched against available catalogs.
    catalogs = model_catalogs()
    last_error = None
    for provider in ("openai_compat", "agentrouter", "gemini"):
        if provider in catalogs:
            try:
                if model_name in catalogs[provider][1]():
                    return provider, model_name
            except ModelDiscoveryError as error:
                last_error = error

    if "agentrouter" in catalogs:
        if last_error:
            raise last_error
        raise ValueError("Model is not available from AgentRouter.")
    if "openai_compat" in catalogs:
        return "openai_compat", model_name
    if last_error:
        raise last_error
    raise ValueError("Model is not available from the AI provider.")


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
    "list_provider_models",
    "resolve_model",
]
