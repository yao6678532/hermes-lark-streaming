"""Cross-provider reasoning shapes and the host's whole-turn reasoning contract."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any


async def cross_api_reasoning_checks(adapter: Any, provider: Any) -> dict[str, bool]:
    from agent.turn_finalizer import _last_turn_reasoning
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent, ProcessingOutcome
    from gateway.run_turn_persistence import GatewayTurnPersistenceMixin
    from gateway.session import SessionSource
    from gateway.session_context import clear_session_vars, set_session_vars
    from hermes_cli.lifecycle import invoke_hook
    from openai.types.chat import ChatCompletion
    from run_agent import AIAgent

    from hermes_lark_streaming.streaming.segments import SegmentType

    source = SessionSource(platform=Platform("feishu"), chat_id="cross-api-reasoning-chat", user_id="owner")
    renderer = GatewayTurnPersistenceMixin()
    renderer._show_reasoning = True
    checks: dict[str, bool] = {}
    counter = 0

    async def start() -> tuple[Any, Any, Any]:
        nonlocal counter
        counter += 1
        event = MessageEvent(text="Offline reasoning format", message_id=f"cross-api-{counter}", source=source)
        await adapter.on_processing_start(event)
        key = adapter._event_session_key(event)
        tokens = set_session_vars(platform="feishu", chat_id=source.chat_id, session_key=key,
                                  session_id=f"physical-cross-api-{counter}", message_id=event.message_id)
        return event, adapter.bridge.messages[event.message_id], tokens

    def identity(turn: Any) -> dict[str, Any]:
        return {"session_id": f"physical-{turn.message_id}", "turn_id": f"turn-{turn.message_id}",
                "platform": "feishu", "model": "offline-format-contract"}

    async def api(turn: Any, iteration: int, message: Any) -> None:
        ids = identity(turn)
        invoke_hook("pre_api_request", **ids, api_call_count=iteration)
        invoke_hook("post_api_request", **ids, api_call_count=iteration,
                    api_request_id=f"{turn.message_id}-api-{iteration}", assistant_message=message)
        await adapter.bridge.drain()

    async def final(turn: Any, history: list[dict[str, Any]], body: str) -> None:
        invoke_hook("post_llm_call", **identity(turn), conversation_history=history, assistant_response=body)
        await adapter.bridge.drain()

    def history(reasoning: str | None, body: str) -> list[dict[str, Any]]:
        return [{"role": "user", "content": "Current request"},
                {"role": "assistant", "reasoning": reasoning, "content": None, "tool_calls": [{}]},
                {"role": "tool", "content": "Tool completed"}, {"role": "assistant", "content": body}]

    def project(rows: list[dict[str, Any]], body: str) -> str:
        return renderer._hmwa_prepend_reasoning({"last_reasoning": _last_turn_reasoning(rows)}, body, source, False)

    def answers(turn: Any) -> list[str]:
        return [s.text for s in adapter.cards._sessions[turn.message_id].active_segments()
                if s.type == SegmentType.ANSWER]

    def reasoning_segments(turn: Any) -> list[Any]:
        return [s for s in adapter.cards._sessions[turn.message_id].active_segments()
                if s.type == SegmentType.REASONING]

    # The exact failing shape: the real agent performs a tool call with
    # reasoning_content, then answers without any reasoning on the final API.
    event, turn, tokens = await start()
    session_id = f"physical-{turn.message_id}"
    agent = AIAgent(model="gpt-4.1-mini", provider="openai", api_mode="chat_completions",
                    base_url="https://offline.invalid/v1", api_key="offline", enabled_toolsets=["memory"],
                    max_iterations=3, quiet_mode=True, skip_context_files=True,
                    skip_background_review=True, session_id=session_id, platform="feishu")
    thought = "Read-only verification before the tool.\nCheck the installed dashboard command."
    body = "Final approved answer after the tool."
    call = {"id": "cross-api-tool", "type": "function", "function": {
        "name": "memory", "arguments": json.dumps({"action": "add", "target": "memory",
                                                    "content": "offline cross-api contract fact"})}}
    for message, finish in (({"role": "assistant", "content": None, "reasoning_content": thought,
                              "tool_calls": [call]}, "tool_calls"),
                            ({"role": "assistant", "content": body}, "stop")):
        provider.REPLIES.append(ChatCompletion.model_validate({
            "id": "offline-cross-api", "object": "chat.completion", "created": 0, "model": "gpt-4.1-mini",
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        }))
    try:
        result = await asyncio.to_thread(agent.run_conversation, "Offline cross-API reasoning")
        assert result["last_reasoning"] == thought and result["final_response"] == body
        decorated = renderer._hmwa_prepend_reasoning(result, body, source, False)
        assert (await adapter.send(source.chat_id, decorated, metadata={"notify": True})).success
        assert answers(turn) == [body], "Tool-step reasoning duplicated in final answer with reasoning-empty final API"
        assert turn.final_reasoning == thought and turn.final_answer == body
        assert turn.expected_reasoning[max(turn.expected_reasoning)] == ""
        await adapter.on_processing_complete(event, ProcessingOutcome.SUCCESS)
        checks["real_agent_tool_reasoning_is_not_duplicated_when_final_api_has_no_reasoning"] = True
    finally:
        clear_session_vars(tokens)
        agent.release_clients()

    # Real host extractors normalize these provider protocol shapes. Model
    # names and endpoints never determine whether the adapter removes chrome.
    variants = [
        ("reasoning", SimpleNamespace(content=None, reasoning="Native reasoning"), "Native reasoning"),
        ("reasoning_content", SimpleNamespace(content=None, reasoning_content="DeepSeek-style reasoning"),
         "DeepSeek-style reasoning"),
        ("details_summary", SimpleNamespace(content=None, reasoning_details=[
            {"type": "reasoning.summary", "summary": "Unified summary"},
            {"type": "reasoning.encrypted", "data": "OPAQUE_DO_NOT_DISPLAY"},
        ]), "Unified summary"),
        ("details_thinking", SimpleNamespace(content=None, reasoning_details=[{"thinking": "Thinking detail"}]),
         "Thinking detail"),
        ("typed_thinking", SimpleNamespace(content=[{"type": "thinking", "thinking": "Typed block reasoning"}]),
         "Typed block reasoning"),
        ("inline_think", SimpleNamespace(content="<think>Inline reasoning</think>"), "Inline reasoning"),
        ("normalized_only", SimpleNamespace(content=None), "Normalized turn reasoning"),
        ("combined_fields", SimpleNamespace(content=None, reasoning="Shared text", reasoning_content="Shared text",
                                             reasoning_details=[{"summary": "Extra detail"}]),
         "Shared text\n\nExtra detail"),
        ("encrypted_only", SimpleNamespace(content=None, reasoning_details=[
            {"type": "reasoning.encrypted", "data": "OPAQUE_DO_NOT_DISPLAY"}]), None),
    ]
    for name, message, canonical in variants:
        event, turn, tokens = await start()
        try:
            body = f"Approved {name} answer 中文 😀\n[reference](https://example.com)"
            rows = history(canonical, body)
            await api(turn, 1, message)
            await api(turn, 2, SimpleNamespace(content=body))
            await final(turn, rows, body)
            assert (await adapter.send(source.chat_id, project(rows, body), metadata={"notify": True})).success
            assert answers(turn) == [body]
            if canonical:
                assert sum(canonical in s.text for s in reasoning_segments(turn)) == 1
            else:
                assert not reasoning_segments(turn)
            assert "OPAQUE_DO_NOT_DISPLAY" not in "".join(s.text for s in reasoning_segments(turn))
            await adapter.on_processing_complete(event, ProcessingOutcome.SUCCESS)
        finally:
            clear_session_vars(tokens)
        checks[f"cross_api_canonical_reasoning_format_{name}"] = True

    event, turn, tokens = await start()
    try:
        body = "Final body without per-API observations"
        rows = history("Canonical complete reasoning", body)
        await final(turn, rows, body)
        await adapter.send(source.chat_id, project(rows, body), metadata={"notify": True})
        assert answers(turn) == [body]
        await api(turn, 1, SimpleNamespace(content=None, reasoning_content="Canonical complete reasoning"))
        await api(turn, 2, SimpleNamespace(content=body))
        assert answers(turn) == [body]
        assert [s.text for s in reasoning_segments(turn)] == ["Canonical complete reasoning"]
        await adapter.on_processing_complete(event, ProcessingOutcome.SUCCESS)
    finally:
        clear_session_vars(tokens)
    checks["canonical_final_survives_missing_then_late_api_observations_without_duplicate_panel"] = True

    event, turn, tokens = await start()
    try:
        thought = "Example reasoning"
        example = renderer._hmwa_prepend_reasoning({"last_reasoning": thought}, "Intentional example", source, False)
        await api(turn, 1, SimpleNamespace(content="Raw model draft", reasoning_content=thought))
        await adapter.send(source.chat_id, example, metadata={"notify": True})
        await final(turn, [{"role": "user", "content": "Current request"},
                           {"role": "assistant", "reasoning": thought, "content": example}], example)
        assert answers(turn) == [example], "Late canonical result must restore an authored example"
        await adapter.on_processing_complete(event, ProcessingOutcome.SUCCESS)
    finally:
        clear_session_vars(tokens)
    checks["late_canonical_transformed_answer_restores_model_authored_native_looking_example"] = True

    event, turn, tokens = await start()
    try:
        old_thought = "Reasoning from the preceding user turn"
        example = renderer._hmwa_prepend_reasoning({"last_reasoning": old_thought}, "Keep this example", source, False)
        rows = [{"role": "user", "content": "Old request"}, {"role": "assistant", "reasoning": old_thought},
                {"role": "user", "content": "Current request"}, {"role": "assistant", "content": example}]
        await api(turn, 1, SimpleNamespace(content=example))
        invoke_hook("post_llm_call", **{**identity(turn), "turn_id": "foreign-child"},
                    conversation_history=history("Foreign reasoning", "Wrong body"), assistant_response="Wrong body")
        await adapter.bridge.drain()
        assert turn.final_answer is None
        await final(turn, rows, example)
        assert turn.final_reasoning == ""
        await adapter.send(source.chat_id, project(rows, example), metadata={"notify": True})
        assert answers(turn) == [example]
        await adapter.on_processing_complete(event, ProcessingOutcome.SUCCESS)
    finally:
        clear_session_vars(tokens)
    checks["final_reasoning_respects_user_turn_boundary_and_foreign_child_identity"] = True
    return checks
