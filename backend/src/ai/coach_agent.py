"""Backend-controlled, read-only tool loop for AI Coach."""

import asyncio
import json
import logging
from collections.abc import Iterator
from typing import Any, cast

import httpx
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import BaseTool, StructuredTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from src.ai.coach_tools import MAX_TOOL_CALLS, ToolCallRecord, coach_tool_functions
from src.ai.openai_compat_client import provider_config, uses_responses_api
from src.ai.prompts import COACH_SYSTEM_PROMPT
from src.config import get_settings

logger = logging.getLogger(__name__)
_INCOMPLETE_ANSWER_MESSAGE = "The AI response ended without a final answer. Retry this response."


class _SkipNullStream:
    """Filter AgentRouter's null SSE events before LangChain parses them."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def __enter__(self) -> "_SkipNullStream":
        self._stream.__enter__()
        return self

    def __exit__(self, *args: Any) -> bool | None:
        return cast("bool | None", self._stream.__exit__(*args))

    def __iter__(self) -> Iterator[Any]:
        return (chunk for chunk in self._stream if chunk is not None)


class _AgentRouterCompletions:
    """Preserve normal completions while filtering invalid AgentRouter stream events."""

    def __init__(self, completions: Any) -> None:
        self._completions = completions

    def create(self, *args: Any, **kwargs: Any) -> Any:
        response = self._completions.create(*args, **kwargs)
        return _SkipNullStream(response) if kwargs.get("stream") else response


class _AgentRouterChatOpenAI(ChatOpenAI):
    """Preserve AgentRouter's non-standard reasoning content."""

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict[str, Any],
        default_chunk_class: type[Any],
        base_generation_info: dict[str, Any] | None,
    ) -> Any:
        generation_chunk = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        choices = chunk.get("choices")
        if generation_chunk is None or not isinstance(choices, list) or not choices:
            return generation_chunk
        delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
        reasoning = delta.get("reasoning_content") if isinstance(delta, dict) else None
        if isinstance(reasoning, str) and reasoning:
            generation_chunk.message.additional_kwargs["reasoning_content"] = reasoning
        return generation_chunk

    def _create_chat_result(
        self, response: Any, generation_info: dict[str, Any] | None = None
    ) -> Any:
        result = super()._create_chat_result(response, generation_info)
        response_dict = response if isinstance(response, dict) else response.model_dump()
        choices = response_dict.get("choices")
        if not isinstance(choices, list):
            return result
        for generation, choice in zip(result.generations, choices, strict=False):
            message = choice.get("message") if isinstance(choice, dict) else None
            reasoning = message.get("reasoning_content") if isinstance(message, dict) else None
            if isinstance(reasoning, str) and reasoning:
                generation.message.additional_kwargs["reasoning_content"] = reasoning
        return result


def _messages(
    question: str,
    context: str,
    history: list[dict[str, str]] | None,
    images: list[str] | None = None,
) -> list[BaseMessage]:
    messages: list[BaseMessage] = [SystemMessage(content=COACH_SYSTEM_PROMPT)]
    for item in (history or [])[-12:]:
        if item["role"] == "assistant":
            messages.append(AIMessage(content=item["content"]))
        elif item["role"] == "user":
            messages.append(HumanMessage(content=item["content"]))
    text_content = f"{context}\n\nAthlete Question:\n{question}"
    if images:
        content_blocks: list[dict[str, Any]] = [{"type": "text", "text": text_content}]
        for img in images:
            url_str = img if isinstance(img, str) else str(img)
            content_blocks.append({"type": "image_url", "image_url": {"url": url_str}})
        messages.append(HumanMessage(content=content_blocks))
    else:
        messages.append(HumanMessage(content=text_content))
    return messages


def _model(provider: str, model_name: str) -> ChatGoogleGenerativeAI | ChatOpenAI:
    settings = get_settings()
    if provider == "gemini":
        return ChatGoogleGenerativeAI(
            model=model_name,
            api_key=settings.gemini_api_key,
            temperature=0.7,
            request_timeout=60,
            include_thoughts=True,
        )
    config = provider_config(provider)
    responses_api = uses_responses_api(provider, model_name)
    reasoning_effort = settings.agentrouter_reasoning_effort if provider == "agentrouter" else None
    chat_openai = cast(
        "Any", _AgentRouterChatOpenAI if provider == "agentrouter" else ChatOpenAI
    )
    model = cast(
        "ChatGoogleGenerativeAI | ChatOpenAI",
        chat_openai(
            model=model_name,
            api_key=SecretStr(config.api_key),
            base_url=config.base_url,
            default_headers=config.headers,
            temperature=None if responses_api else 0.7,
            timeout=httpx.Timeout(60.0, connect=30.0, read=300.0) if responses_api else 60,
            max_retries=0,
            **(
                {
                    "use_responses_api": True,
                    "output_version": "responses/v1",
                    "store": False,
                    "include": ["reasoning.encrypted_content"],
                    "reasoning": {
                        "summary": "auto",
                        **({"effort": reasoning_effort} if reasoning_effort else {}),
                    },
                }
                if responses_api
                else {"extra_body": {"reasoning": {"enabled": True, "effort": reasoning_effort}}}
                if reasoning_effort
                else {}
            ),
        ),
    )
    if provider == "agentrouter" and isinstance(model, ChatOpenAI):
        model.client = _AgentRouterCompletions(model.client)
    return model


def _content(message: BaseMessage) -> str:
    if isinstance(message.content, str):
        return message.content
    return "\n".join(
        block["text"]
        for block in message.content
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    )


def _stream_text(chunk: AIMessageChunk, thinking_open: bool) -> tuple[str, bool]:
    """Convert compatible-provider reasoning chunks into the UI's think markers."""
    reasoning = chunk.additional_kwargs.get("reasoning_content")
    if not reasoning and isinstance(chunk.content, list):
        reasoning = "".join(
            summary["text"]
            for block in chunk.content
            if isinstance(block, dict) and block.get("type") == "reasoning"
            for summary in block.get("summary", [])
            if isinstance(summary, dict) and isinstance(summary.get("text"), str)
        )
    output = ""
    if isinstance(reasoning, str) and reasoning:
        output = ("" if thinking_open else "<think>") + reasoning
        thinking_open = True

    text = _content(chunk)
    if text:
        output += ("</think>\n" if thinking_open else "") + text
        thinking_open = False
    return output, thinking_open


def _gemini_content(message: BaseMessage) -> str:
    if isinstance(message.content, str):
        return message.content
    return "".join(
        block if isinstance(block, str) else block["text"]
        for block in message.content
        if isinstance(block, str)
        or (block.get("type") == "text" and isinstance(block.get("text"), str))
    )


def _gemini_stream_text(chunk: AIMessageChunk, thinking_open: bool) -> tuple[str, bool]:
    """Keep Gemini thought summaries separate without altering streamed text parts."""
    blocks = [chunk.content] if isinstance(chunk.content, str) else chunk.content
    output = ""
    for block in blocks:
        is_thought = isinstance(block, dict) and block.get("type") == "thinking"
        text = block if isinstance(block, str) else block.get("thinking" if is_thought else "text")
        if not isinstance(text, str) or not text:
            continue
        if is_thought and not thinking_open:
            output += "<think>"
        elif not is_thought and thinking_open:
            output += "</think>\n"
        output += text
        thinking_open = is_thought
    return output, thinking_open


def _tool_activity(response: AIMessage) -> str:
    names = [
        str(call.get("name", "")).removeprefix("get_").replace("_", " ")
        for call in response.tool_calls
    ]
    readable_names = [name for name in names if name]
    return f"Checking {', '.join(readable_names) or 'training data'}."


def _tool_result(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), default=str)


def _tools(user_id: str, event_loop: asyncio.AbstractEventLoop) -> list[BaseTool]:
    functions = coach_tool_functions(user_id, event_loop)
    return [StructuredTool.from_function(function) for function in functions]


def _provider_tools(tools: list[BaseTool]) -> list[dict[str, Any]]:
    """Return gateway-safe OpenAI tool schemas."""
    schemas = [convert_to_openai_tool(tool) for tool in tools]
    for schema in schemas:
        parameters = schema["function"]["parameters"]
        if parameters.get("type") == "object":
            parameters.setdefault("required", [])
    return schemas


def _message_chunk(message: AIMessage) -> AIMessageChunk:
    return AIMessageChunk(
        content=message.content,
        additional_kwargs=message.additional_kwargs,
        id=message.id,
        tool_calls=message.tool_calls,
    )


def _append_tool_results(
    response: AIMessage,
    tools_by_name: dict[str, BaseTool],
    messages: list[BaseMessage],
    tool_calls: list[ToolCallRecord],
) -> None:
    messages.append(response)
    for index, call in enumerate(response.tool_calls):
        name = str(call.get("name", ""))
        call_id = str(call.get("id") or f"tool-{index}")
        tool = tools_by_name.get(name)
        arguments = call.get("args", {})
        if not isinstance(arguments, dict):
            arguments = {}
        if len(tool_calls) >= MAX_TOOL_CALLS:
            result: dict[str, str] = {"error": "Tool call limit reached."}
            status = "error"
        elif tool is None:
            result = {"error": "Unknown tool."}
            status = "error"
        elif any(record["name"] == name and record["arguments"] == arguments for record in tool_calls):
            result = {"error": "Duplicate tool call ignored."}
            status = "error"
        else:
            try:
                record: ToolCallRecord = {"name": name, "arguments": arguments}
                tool_calls.append(record)
                result = tool.invoke(arguments)
                record["result"] = result
                knowledge = result.get("knowledge") if name == "search_coaching_knowledge" else None
                if isinstance(knowledge, list) and all(isinstance(excerpt, str) for excerpt in knowledge):
                    record["display_result"] = {"knowledge": knowledge}
                elif name == "web_search":
                    sources = result.get("sources")
                    if isinstance(sources, list):
                        record["display_result"] = {
                            "sources": [
                                {
                                    "title": str(item.get("title", "")),
                                    "url": str(item.get("url", "")),
                                    "snippet": str(item.get("snippet", "")),
                                }
                                for item in sources
                                if isinstance(item, dict) and "title" in item and "url" in item
                            ]
                        }
                status = "error" if "error" in result else "success"
            except Exception:
                logger.exception("AI Coach tool failed", extra={"tool_name": name})
                result = {"error": "Tool failed."}
                record["result"] = result
                status = "error"
        messages.append(
            ToolMessage(
                content=_tool_result(result),
                name=name,
                tool_call_id=call_id,
                status=status,
            )
        )


def _streamed_tool_response(response: AIMessageChunk) -> AIMessage:
    return AIMessage(
        content=response.content,
        additional_kwargs=response.additional_kwargs,
        id=response.id,
        tool_calls=response.tool_calls,
    )


def _prepare_tool_messages(
    provider: str,
    model_name: str,
    question: str,
    context: str,
    history: list[dict[str, str]] | None,
    user_id: str,
    event_loop: asyncio.AbstractEventLoop,
    tool_calls: list[ToolCallRecord],
    images: list[str] | None = None,
) -> tuple[ChatGoogleGenerativeAI | ChatOpenAI, list[BaseMessage], BaseMessage | None]:
    """Run the controlled tool loop and return messages ready for a final answer."""
    tools = _tools(user_id, event_loop)
    tools_by_name = {tool.name: tool for tool in tools}
    messages = _messages(question, context, history, images=images)
    model = _model(provider, model_name)

    try:
        provider_tools = _provider_tools(tools) if isinstance(model, ChatOpenAI) else tools
        model_with_tools = model.bind_tools(provider_tools)
        for _ in range(MAX_TOOL_CALLS):
            response = model_with_tools.invoke(messages)
            if not isinstance(response, AIMessage) or not response.tool_calls:
                return model, messages, response

            _append_tool_results(response, tools_by_name, messages, tool_calls)
            if len(tool_calls) >= MAX_TOOL_CALLS:
                break
            messages.append(
                HumanMessage(
                    content="Use these results. Call one more narrow tool only if it is needed."
                )
            )

        messages.append(
            HumanMessage(
                content="Use the tool results above to answer the athlete. Do not call more tools."
            )
        )
        return model, messages, None
    except Exception:
        logger.exception("AI Coach controlled tool loop failed", extra={"provider": provider})
        raise


def ask_coach_with_tools(
    provider: str,
    model_name: str,
    question: str,
    context: str,
    history: list[dict[str, str]] | None,
    user_id: str,
    event_loop: asyncio.AbstractEventLoop,
    tool_calls: list[ToolCallRecord],
    images: list[str] | None = None,
) -> str:
    """Run read-only tools, then return the final coach answer."""
    model, messages, completed_response = _prepare_tool_messages(
        provider, model_name, question, context, history, user_id, event_loop, tool_calls, images=images
    )
    if completed_response is not None:
        return _content(completed_response) or "No response from AI."
    return _content(model.invoke(messages)) or "No response from AI."


def ask_coach_with_tools_stream(
    provider: str,
    model_name: str,
    question: str,
    context: str,
    history: list[dict[str, str]] | None,
    user_id: str,
    event_loop: asyncio.AbstractEventLoop,
    tool_calls: list[ToolCallRecord],
    images: list[str] | None = None,
) -> Iterator[str]:
    """Run read-only tools and stream compatible provider responses."""
    tools = _tools(user_id, event_loop)
    tools_by_name = {tool.name: tool for tool in tools}
    messages = _messages(question, context, history, images=images)
    model = _model(provider, model_name)
    provider_tools = _provider_tools(tools) if isinstance(model, ChatOpenAI) else tools
    model_with_tools = model.bind_tools(provider_tools)
    thinking_open = False
    stream_text = _gemini_stream_text if provider == "gemini" else _stream_text
    answer_content = _gemini_content if provider == "gemini" else _content

    for _ in range(MAX_TOOL_CALLS):
        response: AIMessageChunk | None = None
        for chunk in model_with_tools.stream(messages):
            if response is None:
                response = cast("AIMessageChunk", chunk)
            else:
                response = cast("AIMessageChunk", response + chunk)
            text, thinking_open = stream_text(chunk, thinking_open)
            if text:
                yield text

        if response is None or not response.tool_calls:
            if thinking_open:
                yield "</think>\n"
            if response is None or not answer_content(response).strip():
                logger.warning(
                    "AI Coach stream ended without a final answer", extra={"provider": provider}
                )
                yield _INCOMPLETE_ANSWER_MESSAGE
            return

        activity = _tool_activity(_streamed_tool_response(response))
        if thinking_open:
            yield f"\n{activity}</think>\n<tool-thought>\n"
        else:
            yield f"<think>{activity}</think>\n<tool-thought>\n"
        thinking_open = False

        _append_tool_results(_streamed_tool_response(response), tools_by_name, messages, tool_calls)
        if len(tool_calls) >= MAX_TOOL_CALLS:
            break
        messages.append(
            HumanMessage(
                content="Use these results. Call one more narrow tool only if it is needed."
            )
        )

    messages.append(
        HumanMessage(
            content="Use the tool results above to answer the athlete. Do not call more tools."
        )
    )
    has_final_answer = False
    for chunk in model.stream(messages):
        has_final_answer = has_final_answer or bool(answer_content(chunk).strip())
        text, thinking_open = stream_text(cast("AIMessageChunk", chunk), thinking_open)
        if text:
            yield text
    if thinking_open:
        yield "</think>\n"
    if not has_final_answer:
        logger.warning("AI Coach stream ended without a final answer", extra={"provider": provider})
        yield _INCOMPLETE_ANSWER_MESSAGE
