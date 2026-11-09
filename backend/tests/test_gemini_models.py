from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from fastapi import HTTPException
from google.genai import types

from src import ai
from src.ai import gemini_client
from src.ai.openai_compat_client import ModelDiscoveryError
from src.api.routes import ai_routes


@pytest.fixture
def gemini_api(monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
    client = MagicMock()
    client.__enter__.return_value = client
    monkeypatch.setattr(gemini_client, "get_client", lambda: client)
    gemini_client._discover_models.cache_clear()
    yield client
    gemini_client._discover_models.cache_clear()


def test_discovery_iterates_all_models_filters_and_caches(gemini_api: MagicMock) -> None:
    rows = [
        types.Model(name="models/gemini-z-new", supported_actions=["generateContent"]),
        types.Model(name="models/embedding", supported_actions=["embedContent"]),
        types.Model(name="models/gemma-new", supported_actions=["generateContent"]),
        types.Model(name="models/gemini-no-chat", supported_actions=["embedContent"]),
        types.Model(name="models/gemini-no-actions"),
        types.Model(supported_actions=["generateContent"]),
        types.Model(name="models/gemini-a-new", supported_actions=["generateContent"]),
    ]
    pager = MagicMock()
    pager.page = rows[:1]
    pager.__iter__.return_value = iter(rows)
    gemini_api.models.list.return_value = pager

    assert gemini_client.list_models() == ["gemini-a-new", "gemini-z-new"]
    assert gemini_client.list_models() == ["gemini-a-new", "gemini-z-new"]
    gemini_api.models.list.assert_called_once()
    gemini_api.__exit__.assert_called_once()


def test_discovery_refreshes_after_cache_expiry(
    gemini_api: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    gemini_api.models.list.return_value = [
        types.Model(name="models/gemini-new", supported_actions=["generateContent"])
    ]
    monkeypatch.setattr(gemini_client.time, "monotonic", lambda: 0)
    assert gemini_client.list_models() == ["gemini-new"]
    monkeypatch.setattr(gemini_client.time, "monotonic", lambda: 300)
    assert gemini_client.list_models() == ["gemini-new"]
    assert gemini_api.models.list.call_count == 2


@pytest.mark.parametrize("failure", [False, True])
def test_discovery_never_invents_models(gemini_api: MagicMock, failure: bool) -> None:
    if failure:
        gemini_api.models.list.side_effect = OSError("Provider unavailable")
    else:
        gemini_api.models.list.return_value = []

    with pytest.raises(ModelDiscoveryError):
        gemini_client.list_models()


def test_default_and_selection_use_discovered_models(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        gemini_client, "list_models", lambda: ["gemini-a-preview", "gemini-future-flash"]
    )
    monkeypatch.setattr(ai, "_agentrouter_ready", lambda: False)
    monkeypatch.setattr(ai, "_openai_compat_ready", lambda: False)
    monkeypatch.setattr(ai, "_gemini_ready", lambda: True)

    assert gemini_client.select_model() == "gemini-future-flash"
    assert ai.resolve_model(None) == ("gemini", "gemini-future-flash")
    assert ai.resolve_model("gemini:gemini-a-preview") == ("gemini", "gemini-a-preview")
    with pytest.raises(ValueError, match="not available"):
        ai.resolve_model("gemini:removed-model")


def test_preview_only_list_still_has_a_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gemini_client, "list_models", lambda: ["gemini-new-preview"])
    assert gemini_client.select_model() == "gemini-new-preview"


def test_retry_chain_only_uses_listed_models_and_remains_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    models = [f"gemini-new-{index}" for index in range(6)]
    monkeypatch.setattr(gemini_client, "list_models", lambda: models)
    assert gemini_client._build_model_chain(models[-1]) == [models[-1], *models[:3]]


@pytest.mark.asyncio
async def test_models_route_returns_discovered_gemini_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gemini_client, "list_models", lambda: ["gemini-future-flash"])
    monkeypatch.setattr(ai, "_agentrouter_ready", lambda: False)
    monkeypatch.setattr(ai, "_openai_compat_ready", lambda: False)
    monkeypatch.setattr(ai, "_gemini_ready", lambda: True)
    monkeypatch.setattr(
        ai_routes,
        "get_settings",
        lambda: SimpleNamespace(agentrouter_api_key="", gemini_api_key="configured"),
    )

    response = await ai_routes.get_models()

    assert response.models == ["gemini:gemini-future-flash"]
    assert response.default_model in response.models


@pytest.mark.asyncio
async def test_stale_gemini_session_is_rejected_before_saving_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ai_routes, "_ai_enabled", lambda: True)
    monkeypatch.setattr(ai_routes, "list_models", lambda: ["gemini:gemini-new"])
    monkeypatch.setattr(gemini_client, "list_models", lambda: ["gemini-new"])
    db = AsyncMock()
    db.execute.return_value.scalar_one_or_none = Mock(
        return_value=Mock(model_name="gemini:gemini-removed")
    )

    with pytest.raises(HTTPException) as exc:
        await ai_routes.session_ask_stream("session-id", ai_routes.AskRequest(question="Hi"), db)

    assert exc.value.status_code == 400
    db.add.assert_not_called()
    db.commit.assert_not_awaited()
