import asyncio
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import httpx
import pytest
from langchain_core.messages import AIMessageChunk, HumanMessage, ToolMessage
from langchain_openai import ChatOpenAI
from openai import APITimeoutError, OpenAI

from src import ai
from src.ai import coach_agent, openai_compat_client


@pytest.fixture
def responses_model(monkeypatch: pytest.MonkeyPatch) -> ChatOpenAI:
    monkeypatch.setattr(
        coach_agent,
        "provider_config",
        lambda _provider: SimpleNamespace(
            api_key="test-key", base_url="https://agentrouter.test/v1", headers={}
        ),
    )
    monkeypatch.setattr(
        coach_agent,
        "get_settings",
        lambda: SimpleNamespace(agentrouter_reasoning_effort="low"),
    )
    return cast("ChatOpenAI", coach_agent._model("agentrouter", "gpt-6.1-sol"))


def test_agentrouter_gpt_uses_native_responses_payload(responses_model: ChatOpenAI) -> None:
    payload = responses_model._get_request_payload([HumanMessage(content="Hello")])

    assert responses_model.use_responses_api is True
    assert payload["input"] == [{"content": "Hello", "role": "user", "type": "message"}]
    assert payload["store"] is False
    assert payload["include"] == ["reasoning.encrypted_content"]
    assert payload["reasoning"] == {"effort": "low", "summary": "auto"}
    assert not {"messages", "temperature", "extra_body"} & payload.keys()


def test_agentrouter_can_wait_for_headers_beyond_three_minutes(
    responses_model: ChatOpenAI,
) -> None:
    attempts = 0

    def delayed_headers(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if request.extensions["timeout"]["read"] < 240:
            raise httpx.ReadTimeout("Simulated headers arrive after 240 seconds.", request=request)
        assert request.extensions["timeout"]["read"] == 300
        assert request.extensions["timeout"]["connect"] == 30
        assert request.url.path == "/v1/responses"
        event = {
            "type": "response.output_text.delta",
            "output_index": 0,
            "content_index": 0,
            "item_id": "msg_test",
            "sequence_number": 0,
            "delta": "OK",
        }
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n",
        )

    timeout = responses_model.root_client.timeout
    with httpx.Client(
        transport=httpx.MockTransport(delayed_headers), timeout=timeout
    ) as http_client:
        responses_model.root_client = OpenAI(
            api_key="test-key",
            base_url="https://agentrouter.test/v1",
            http_client=http_client,
            timeout=timeout,
            max_retries=0,
        )
        chunks = list(responses_model.stream([HumanMessage(content="Reply OK")]))

    assert "".join(coach_agent._content(chunk) for chunk in chunks) == "OK"
    assert attempts == 1


def test_timeout_has_an_actionable_message() -> None:
    error = APITimeoutError(request=httpx.Request("POST", "https://agentrouter.test/v1/responses"))
    assert ai._user_facing_error(error) == "The AI provider timed out. Please retry."


def test_responses_tool_continuation_keeps_reasoning_and_call_ids(
    responses_model: ChatOpenAI,
) -> None:
    chunk = AIMessageChunk(
        content=[
            {
                "type": "reasoning",
                "id": "rs_test",
                "summary": [{"type": "summary_text", "text": "Check the number."}],
                "encrypted_content": "opaque-reasoning",
            },
            {
                "type": "function_call",
                "id": "fc_test",
                "call_id": "call_test",
                "name": "get_test_number",
                "arguments": "{}",
                "status": "completed",
            },
        ],
        tool_calls=[{"name": "get_test_number", "args": {}, "id": "call_test"}],
    )
    response = coach_agent._streamed_tool_response(chunk)
    payload = responses_model._get_request_payload(
        [
            HumanMessage(content="Get the number"),
            response,
            ToolMessage(content='{"number":7}', tool_call_id="call_test"),
        ]
    )

    reasoning = next(item for item in payload["input"] if item.get("type") == "reasoning")
    assert reasoning["encrypted_content"] == "opaque-reasoning"
    calls = [item for item in payload["input"] if item.get("type") == "function_call"]
    assert len(calls) == 1
    assert calls[0]["call_id"] == "call_test"
    assert payload["input"][-1] == {
        "type": "function_call_output",
        "call_id": "call_test",
        "output": '{"number":7}',
    }


def test_responses_reasoning_is_rendered_before_answer() -> None:
    thinking, is_open = coach_agent._stream_text(
        AIMessageChunk(
            content=[{"type": "reasoning", "summary": [{"type": "summary_text", "text": "Check."}]}]
        ),
        False,
    )
    answer, is_open = coach_agent._stream_text(
        AIMessageChunk(content=[{"type": "text", "text": "Answer."}]), is_open
    )

    assert thinking + answer == "<think>Check.</think>\nAnswer."
    assert is_open is False


def test_native_coach_stream_yields_reasoning_before_consuming_answer(
    responses_model: ChatOpenAI, monkeypatch: pytest.MonkeyPatch
) -> None:
    consumed: list[int] = []
    events = [
        SimpleNamespace(
            type="response.reasoning_summary_text.delta",
            output_index=0,
            summary_index=0,
            delta="Checking ",
        ),
        SimpleNamespace(
            type="response.reasoning_summary_text.delta",
            output_index=0,
            summary_index=0,
            delta="recovery.",
        ),
        SimpleNamespace(
            type="response.output_text.delta",
            output_index=1,
            content_index=0,
            delta="Answer.",
        ),
    ]
    stream = MagicMock()
    stream.__enter__.return_value = stream

    def event_iterator() -> Iterator[SimpleNamespace]:
        for index, event in enumerate(events):
            consumed.append(index)
            yield event

    stream.__iter__.side_effect = event_iterator
    monkeypatch.setattr(responses_model.root_client.responses, "create", lambda **_kwargs: stream)
    monkeypatch.setattr(coach_agent, "_model", lambda _provider, _model: responses_model)
    monkeypatch.setattr(coach_agent, "_tools", lambda _user, _loop: [])

    loop = asyncio.new_event_loop()
    try:
        output = coach_agent.ask_coach_with_tools_stream(
            "agentrouter", "gpt-6.1-sol", "Question", "Context", None, "user", loop, []
        )
        assert next(output) == "<think>Checking "
        assert consumed == [0]
        assert next(output) == "recovery."
        assert consumed == [0, 1]
        assert next(output) == "</think>\nAnswer."
        assert list(output) == []
    finally:
        loop.close()


def test_direct_response_stream_yields_reasoning_before_answer() -> None:
    client = MagicMock()
    client.responses.create.return_value.__enter__.return_value = iter(
        [
            SimpleNamespace(type="response.reasoning_summary_text.delta", delta="Checking "),
            SimpleNamespace(type="response.reasoning_summary_text.delta", delta="recovery."),
            SimpleNamespace(type="response.output_text.delta", delta="Answer."),
            SimpleNamespace(type="response.completed"),
        ]
    )

    output = openai_compat_client._response_stream(client, "gpt-6.1-sol", [])
    assert next(output) == "<think>Checking "
    assert next(output) == "recovery."
    assert "".join(output) == "</think>\nAnswer."
    assert client.responses.create.call_args.kwargs["reasoning"]["summary"] == "auto"


@pytest.mark.parametrize("event", ["error", None])
def test_direct_response_stream_closes_thinking_before_failure(event: str | None) -> None:
    client = MagicMock()
    events = [SimpleNamespace(type="response.reasoning_summary_text.delta", delta="Checking.")]
    if event:
        events.append(SimpleNamespace(type=event))
    client.responses.create.return_value.__enter__.return_value = iter(events)
    output = openai_compat_client._response_stream(client, "gpt-6.1-sol", [])

    assert next(output) == "<think>Checking."
    assert next(output) == "</think>\n"
    with pytest.raises(RuntimeError, match="failed|before completion"):
        next(output)


@pytest.mark.parametrize("operation", ["ask_coach", "generate_briefing", "generate_postmortem"])
def test_direct_generation_uses_responses(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    client = MagicMock()
    client.responses.create.return_value = SimpleNamespace(status="completed", output_text="OK")
    monkeypatch.setattr(openai_compat_client, "_get_client", lambda _provider: client)
    monkeypatch.setattr(openai_compat_client, "list_models", lambda _provider: ["gpt-6.1-sol"])
    generate = getattr(openai_compat_client, operation)
    args = ("Question", "Context") if operation == "ask_coach" else ("Context",)

    assert generate(*args, provider="agentrouter", model="gpt-6.1-sol") == "OK"
    assert client.responses.create.call_args.kwargs["model"] == "gpt-6.1-sol"
    assert client.responses.create.call_args.kwargs["store"] is False
    client.chat.completions.create.assert_not_called()


@pytest.mark.parametrize("operation", ["ask_coach_stream", "generate_postmortem_stream"])
def test_direct_streaming_uses_responses_events(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    client = MagicMock()
    client.responses.create.return_value.__enter__.return_value = iter(
        [
            SimpleNamespace(type="response.output_text.delta", delta="OK"),
            SimpleNamespace(type="response.completed"),
        ]
    )
    monkeypatch.setattr(openai_compat_client, "_get_client", lambda _provider: client)
    monkeypatch.setattr(openai_compat_client, "list_models", lambda _provider: ["gpt-6.1-sol"])
    generate = getattr(openai_compat_client, operation)
    args = ("Question", "Context") if operation == "ask_coach_stream" else ("Context",)

    assert "".join(generate(*args, provider="agentrouter", model="gpt-6.1-sol")) == "OK"
    client.chat.completions.create.assert_not_called()


@pytest.mark.parametrize("event", ["response.failed", "response.incomplete", "error", None])
def test_response_stream_rejects_failed_or_interrupted_results(event: str | None) -> None:
    client = MagicMock()
    client.responses.create.return_value.__enter__.return_value = iter(
        [SimpleNamespace(type=event)] if event else []
    )
    with pytest.raises(RuntimeError, match="failed|before completion"):
        list(openai_compat_client._response_stream(client, "gpt-6.1-sol", []))


def test_protocol_routing_preserves_other_providers() -> None:
    assert openai_compat_client.uses_responses_api("agentrouter", "gpt-future")
    assert not openai_compat_client.uses_responses_api("agentrouter", "deepseek-v4-flash")
    assert not openai_compat_client.uses_responses_api("openai_compat", "gpt-6.1-sol")
