import asyncio
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from src import ai
from src.ai import gemini_client, list_provider_models, openai_compat_client, resolve_model
from src.api.routes import ai_routes


def test_model_discovery_is_sorted_and_cached(monkeypatch) -> None:
    client = MagicMock()
    client.with_options.return_value = client
    client.models.list.return_value.data = [Mock(id="z-model"), Mock(id="a-model")]
    monkeypatch.setattr(openai_compat_client, "_get_client", lambda _provider: client)
    openai_compat_client._discover_models.cache_clear()
    try:
        assert openai_compat_client.list_models() == ["a-model", "z-model"]
        assert openai_compat_client.list_models() == ["a-model", "z-model"]
        client.models.list.assert_called_once()
        client.with_options.assert_called_once_with(timeout=8.0, max_retries=0)
    finally:
        openai_compat_client._discover_models.cache_clear()


def test_stream_uses_selected_model(monkeypatch) -> None:
    requested: dict[str, str] = {}

    class Completions:
        def create(self, **kwargs):
            requested["model"] = kwargs["model"]
            return []

    client = type(
        "Client",
        (),
        {"chat": type("Chat", (), {"completions": Completions()})()},
    )()
    monkeypatch.setattr(openai_compat_client, "_get_client", lambda: client)

    assert list(openai_compat_client.ask_coach_stream("Question", "Context", model="model-b")) == []
    assert requested["model"] == "model-b"


def test_resolve_model_prefixes(monkeypatch) -> None:
    monkeypatch.setattr(openai_compat_client, "list_models", lambda _provider: ["gpt-5.5"])
    monkeypatch.setattr(gemini_client, "list_models", lambda: ["gemini-3.5-flash"])
    assert resolve_model("openai_compat:claude-sonnet-4.6") == (
        "openai_compat",
        "claude-sonnet-4.6",
    )
    assert resolve_model("gemini:gemini-3.5-flash") == ("gemini", "gemini-3.5-flash")
    assert resolve_model("agentrouter:gpt-5.5") == ("agentrouter", "gpt-5.5")


def test_agentrouter_default_comes_from_discovered_models(monkeypatch) -> None:
    monkeypatch.setattr(ai, "_agentrouter_ready", lambda: True)
    monkeypatch.setattr(ai, "_gemini_ready", lambda: False)
    monkeypatch.setattr(openai_compat_client, "list_models", lambda _provider: ["new-model"])

    assert resolve_model(None) == ("agentrouter", "new-model")
    assert openai_compat_client.select_model("agentrouter") == "new-model"


def test_agentrouter_rejects_models_missing_from_list(monkeypatch) -> None:
    monkeypatch.setattr(openai_compat_client, "list_models", lambda _provider: ["new-model"])

    with pytest.raises(ValueError, match="not available"):
        resolve_model("agentrouter:removed-model")


@pytest.mark.parametrize("failure", [False, True])
def test_agentrouter_discovery_never_invents_models(monkeypatch, failure: bool) -> None:
    client = MagicMock()
    client.with_options.return_value = client
    if failure:
        client.models.list.side_effect = OSError("Provider unavailable")
    else:
        client.models.list.return_value.data = []
    monkeypatch.setattr(openai_compat_client, "_get_client", lambda _provider: client)
    openai_compat_client._discover_models.cache_clear()

    with pytest.raises(openai_compat_client.ModelDiscoveryError):
        openai_compat_client.list_models("agentrouter")


def test_agentrouter_discovers_new_models_without_configuration(monkeypatch) -> None:
    client = MagicMock()
    client.with_options.return_value = client
    client.models.list.return_value.data = [Mock(id="new-model"), Mock(id="another-model")]
    monkeypatch.setattr(openai_compat_client, "_get_client", lambda _provider: client)
    openai_compat_client._discover_models.cache_clear()
    try:
        assert openai_compat_client.list_models("agentrouter") == ["another-model", "new-model"]
        assert openai_compat_client.select_model("agentrouter") == "another-model"
        assert openai_compat_client.select_model("agentrouter", "new-model") == "new-model"
        assert client.models.list.call_count == 1
    finally:
        openai_compat_client._discover_models.cache_clear()


@pytest.mark.asyncio
async def test_models_response_default_is_in_discovered_list(monkeypatch) -> None:
    monkeypatch.setattr(ai, "_agentrouter_ready", lambda: True)
    monkeypatch.setattr(ai, "_openai_compat_ready", lambda: False)
    monkeypatch.setattr(ai, "_gemini_ready", lambda: False)
    monkeypatch.setattr(openai_compat_client, "list_models", lambda _provider: ["new-model"])

    response = await ai_routes.get_models()

    assert response.models == ["agentrouter:new-model"]
    assert response.default_model == "agentrouter:new-model"


@pytest.mark.asyncio
async def test_model_list_failure_returns_service_unavailable(monkeypatch) -> None:
    async def unavailable(_provider: str | None) -> list[ai.ProviderModels]:
        raise openai_compat_client.ModelDiscoveryError("Unable to load AgentRouter models.")

    monkeypatch.setattr(ai_routes, "list_provider_models", unavailable)

    with pytest.raises(HTTPException) as exc:
        await ai_routes.get_models()

    assert exc.value.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable_provider", ["agentrouter", "gemini", "openai_compat"])
async def test_models_endpoint_isolates_provider_outages(
    monkeypatch: pytest.MonkeyPatch, unavailable_provider: str
) -> None:
    gemini_model = "gemini:gemini-flash"
    agentrouter_model = "agentrouter:agent-model"
    okmd_model = "openai_compat:okmd-model"

    def list_models(provider: str = "openai_compat") -> list[str]:
        if provider == unavailable_provider:
            raise openai_compat_client.ModelDiscoveryError(f"{provider} is unavailable.")
        return ["agent-model" if provider == "agentrouter" else "okmd-model"]

    gemini_list = Mock(return_value=["gemini-flash"])
    if unavailable_provider == "gemini":
        gemini_list.side_effect = openai_compat_client.ModelDiscoveryError("Gemini is unavailable.")
    openai_list = Mock(side_effect=list_models)
    monkeypatch.setattr(gemini_client, "list_models", gemini_list)
    monkeypatch.setattr(openai_compat_client, "list_models", openai_list)
    monkeypatch.setattr(ai, "_gemini_ready", lambda: True)
    monkeypatch.setattr(ai, "_agentrouter_ready", lambda: True)
    monkeypatch.setattr(ai, "_openai_compat_ready", lambda: True)

    default = agentrouter_model if unavailable_provider == "gemini" else gemini_model
    selected_provider = default.split(":")[0]
    app = FastAPI()
    app.include_router(ai_routes.router, prefix="/api/ai")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        single = await client.get("/api/ai/models", params={"provider": selected_provider})
        assert single.status_code == 200
        assert single.json()["models"] == [default]
        assert await ai_routes._validated_model(default) == default
        if selected_provider == "gemini":
            openai_list.assert_not_called()
        else:
            gemini_list.assert_not_called()

        failed = await client.get("/api/ai/models", params={"provider": unavailable_provider})
        assert failed.status_code == 503

        combined = await client.get("/api/ai/models")
        assert combined.status_code == 200
        assert combined.json()["models"] == [
            model
            for model in (gemini_model, okmd_model, agentrouter_model)
            if not model.startswith(f"{unavailable_provider}:")
        ]
        assert combined.json()["default_model"] == default


@pytest.mark.asyncio
async def test_stale_session_model_is_rejected_before_saving_messages(monkeypatch) -> None:
    monkeypatch.setattr(ai_routes, "_ai_enabled", lambda: True)
    monkeypatch.setattr(ai, "_agentrouter_ready", lambda: True)
    monkeypatch.setattr(openai_compat_client, "list_models", lambda _provider: ["new-model"])
    db = AsyncMock()
    db.execute.return_value.scalar_one_or_none = Mock(
        return_value=Mock(model_name="agentrouter:removed-model")
    )

    with pytest.raises(HTTPException) as exc:
        await ai_routes.session_ask_stream("session-id", ai_routes.AskRequest(question="Hi"), db)

    assert exc.value.status_code == 400
    db.add.assert_not_called()
    db.commit.assert_not_awaited()


def test_agentrouter_uses_coros_client_metadata() -> None:
    config = openai_compat_client.provider_config("agentrouter")

    assert config.base_url == "https://agentrouter.org/v1"
    assert config.headers == {
        "Originator": "codex_cli_rs",
        "User-Agent": "codex_cli_rs/0.101.0 (Mac OS 26.0.1; arm64) Apple_Terminal/464",
        "Version": "0.101.0",
        "HTTP-Referer": "https://github.com/Takedaxz/coros-performance-analytics",
        "X-Title": "coros-core",
    }


@pytest.mark.asyncio
async def test_list_provider_models(monkeypatch) -> None:
    monkeypatch.setattr(
        openai_compat_client,
        "list_models",
        lambda provider="openai_compat": ["gpt-5.5"]
        if provider == "agentrouter"
        else ["claude-sonnet-4.6"],
    )
    monkeypatch.setattr(gemini_client, "list_models", lambda: ["gemini-3.5-flash"])

    monkeypatch.setattr(ai, "_openai_compat_ready", lambda: True)
    monkeypatch.setattr(ai, "_agentrouter_ready", lambda: True)
    monkeypatch.setattr(ai, "_gemini_ready", lambda: True)

    providers = await list_provider_models()
    assert len(providers) == 3
    assert providers[0]["id"] == "gemini"
    assert providers[0]["models"][0]["id"] == "gemini:gemini-3.5-flash"
    assert providers[1]["id"] == "openai_compat"
    assert providers[1]["models"][0]["id"] == "openai_compat:claude-sonnet-4.6"
    assert providers[2]["id"] == "agentrouter"
    assert providers[2]["models"][0]["id"] == "agentrouter:gpt-5.5"


def test_coach_stream_retries_gemini_quota_errors_with_discovered_model(monkeypatch) -> None:
    requested_models: list[str] = []

    def stream_with_model(
        _provider: str,
        model: str,
        *_args: object,
    ):
        requested_models.append(model)
        if model == "gemini-3.5-flash":
            raise RuntimeError("429 RESOURCE_EXHAUSTED: quota")
        yield "Flash Lite answer"

    monkeypatch.setattr(ai, "resolve_model", lambda _model: ("gemini", "gemini-3.5-flash"))
    monkeypatch.setattr(ai, "ask_coach_with_tools_stream", stream_with_model)
    monkeypatch.setattr(
        gemini_client, "list_models", lambda: ["gemini-3.5-flash", "api-alternative"]
    )

    loop = asyncio.new_event_loop()
    try:
        answer = "".join(
            ai.ask_coach_stream(
                "Question", "Context", user_id="user-id", tool_calls=[], event_loop=loop
            )
        )
    finally:
        loop.close()

    assert answer == "Flash Lite answer"
    assert requested_models == ["gemini-3.5-flash", "api-alternative"]


def test_coach_retries_gemini_quota_errors_with_discovered_model(monkeypatch) -> None:
    requested_models: list[str] = []

    def ask_with_model(_provider: str, model: str, *_args: object) -> str:
        requested_models.append(model)
        if model == "gemini-3.5-flash":
            raise RuntimeError("429 RESOURCE_EXHAUSTED: quota")
        return "Flash Lite answer"

    monkeypatch.setattr(ai, "resolve_model", lambda _model: ("gemini", "gemini-3.5-flash"))
    monkeypatch.setattr(ai, "ask_coach_with_tools", ask_with_model)
    monkeypatch.setattr(
        gemini_client, "list_models", lambda: ["gemini-3.5-flash", "api-alternative"]
    )

    loop = asyncio.new_event_loop()
    try:
        answer = ai.ask_coach(
            "Question", "Context", user_id="user-id", tool_calls=[], event_loop=loop
        )
    finally:
        loop.close()

    assert answer == "Flash Lite answer"
    assert requested_models == ["gemini-3.5-flash", "api-alternative"]


def test_resolve_model_aliases(monkeypatch) -> None:
    monkeypatch.setattr(gemini_client, "list_models", lambda: ["gemini-3.5-flash-lite"])
    assert resolve_model("3.5-flash0lite") == ("gemini", "gemini-3.5-flash-lite")
    assert resolve_model("gemini:3.5-flash0lite") == ("gemini", "gemini-3.5-flash-lite")
    assert resolve_model("3.5-flash-lite") == ("gemini", "gemini-3.5-flash-lite")


def test_generate_postmortem_passes_resolved_model(monkeypatch) -> None:
    monkeypatch.setattr(gemini_client, "list_models", lambda: ["gemini-3.5-flash-lite"])
    passed_model: list[str] = []

    def mock_gemini_postmortem(act_context: str, model: str | None = None) -> str:
        assert act_context == "Activity"
        passed_model.append(model or "")
        return "Postmortem OK"

    monkeypatch.setattr(gemini_client, "generate_postmortem", mock_gemini_postmortem)

    res = ai.generate_postmortem("Activity", model="3.5-flash0lite")
    assert res == "Postmortem OK"
    assert passed_model == ["gemini-3.5-flash-lite"]


def test_postmortem_stream_falls_back_when_primary_is_empty(monkeypatch) -> None:
    monkeypatch.setattr(ai, "resolve_model", lambda _model: ("openai_compat", "gateway-model"))
    monkeypatch.setattr(ai, "_gemini_ready", lambda: True)
    monkeypatch.setattr(
        openai_compat_client,
        "generate_postmortem_stream",
        lambda *_args, **_kwargs: iter(()),
    )
    monkeypatch.setattr(
        gemini_client,
        "generate_postmortem_stream",
        lambda *_args, **_kwargs: iter(("Gemini fallback",)),
    )

    assert "".join(ai.generate_postmortem_stream("Activity")) == "Gemini fallback"


def test_postmortem_stream_falls_back_when_primary_reports_error(monkeypatch) -> None:
    monkeypatch.setattr(ai, "resolve_model", lambda _model: ("agentrouter", "gpt-5.5"))
    monkeypatch.setattr(ai, "_gemini_ready", lambda: True)
    monkeypatch.setattr(
        openai_compat_client,
        "generate_postmortem_stream",
        lambda *_args, **_kwargs: iter(("Error generating postmortem.",)),
    )
    monkeypatch.setattr(
        gemini_client,
        "generate_postmortem_stream",
        lambda *_args, **_kwargs: iter(("Gemini fallback",)),
    )

    assert "".join(ai.generate_postmortem_stream("Activity")) == "Gemini fallback"
