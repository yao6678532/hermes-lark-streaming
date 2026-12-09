"""Real host reasoning projection through the registered card adapter."""

from __future__ import annotations

import os
from copy import deepcopy
from typing import Any
from unittest.mock import patch


async def reasoning_projection_checks(adapter: Any) -> dict[str, bool]:
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent, ProcessingOutcome
    from gateway.run_turn_persistence import GatewayTurnPersistenceMixin
    from gateway.session import SessionSource
    from gateway.session_context import clear_session_vars, set_session_vars

    from hermes_lark_streaming.streaming.segments import SegmentType

    source = SessionSource(platform=Platform("feishu"), chat_id="reasoning-projection-chat", user_id="owner")
    renderer = GatewayTurnPersistenceMixin()
    renderer._show_reasoning = True
    counter = 0

    async def start() -> tuple[Any, Any, Any]:
        nonlocal counter
        counter += 1
        event = MessageEvent(text="Offline projection", message_id=f"projection-{counter}", source=source)
        await adapter.on_processing_start(event)
        key = adapter._event_session_key(event)
        tokens = set_session_vars(platform="feishu", chat_id=source.chat_id, session_key=key,
                                  session_id=f"session-{counter}", message_id=event.message_id)
        turn = adapter.bridge.messages[event.message_id]
        await adapter.bridge.observe("start", key, {"api_call_count": 1})
        return event, turn, tokens

    def project(reasoning: str, body: str) -> str:
        return renderer._hmwa_prepend_reasoning({"last_reasoning": reasoning}, body, source, False)

    async def usage(turn: Any, reasoning: str, body: str, iteration: int = 1) -> None:
        await adapter.bridge.observe("usage", turn.session_key, {
            "api_call_count": iteration, "api_request_id": f"{turn.message_id}-api-{iteration}",
            "_reasoning": reasoning, "_answer": body,
        })

    def answers(turn: Any) -> list[str]:
        session = adapter.cards._sessions[turn.message_id]
        return [s.text for s in session.active_segments() if s.type == SegmentType.ANSWER]

    checks: dict[str, bool] = {}
    config = deepcopy(adapter.cards._cfg._load())
    display = config["display"]["platforms"]["feishu"]
    reasoning = "**Opening the release page**\n```\n中文 😀\n```\n" + "\n".join(f"step {i}" for i in range(20))
    body = "正文只出现一次 😀\n\n```python\nprint('💭 推理\uff1a这是正文示例')\n```\n\n[参考](https://example.com/release)"
    for language in ("en", "zh"):
        for style in ("code", "blockquote", "subtext"):
            display["reasoning_style"] = style
            with patch.dict(os.environ, {"HERMES_LANGUAGE": language}), patch(
                "gateway.run._load_gateway_config", return_value=config
            ):
                event, turn, tokens = await start()
                try:
                    await usage(turn, reasoning, body)
                    decorated = project(reasoning, body)
                    assert decorated != body
                    assert (await adapter.send(source.chat_id, decorated, metadata={"notify": True})).success
                    assert answers(turn) == [body]
                    assert turn.answer == body
                    assert turn.reasoning_segments[1].text == reasoning
                    await adapter.on_processing_complete(event, ProcessingOutcome.SUCCESS)
                finally:
                    clear_session_vars(tokens)
    checks["native_projection_locales_three_styles_long_reasoning_and_inner_fences_keep_answer_exact"] = True

    display["reasoning_style"] = "code"
    with patch("gateway.run._load_gateway_config", return_value=config):
        # Preserve a model-authored example with exactly the native heading and
        # fences. Only an additional outer projection may be removed.
        for outer in (False, True):
            event, turn, tokens = await start()
            try:
                example = project("Example reasoning", "This whole block is an answer example.")
                await usage(turn, "Example reasoning", example)
                content = project("Example reasoning", example) if outer else example
                await adapter.send(source.chat_id, content, metadata={"notify": True})
                assert answers(turn) == [example]
                await adapter.on_processing_complete(event, ProcessingOutcome.SUCCESS)
            finally:
                clear_session_vars(tokens)
        checks["model_authored_native_looking_reasoning_example_is_preserved_verbatim"] = True

        event, turn, tokens = await start()
        try:
            await usage(turn, "Actual private reasoning", "Actual body")
            unrelated = project("A different explanation", "An authored quoted answer")
            await adapter.send(source.chat_id, unrelated, metadata={"notify": True})
            assert answers(turn) == [unrelated]
            await adapter.on_processing_complete(event, ProcessingOutcome.SUCCESS)
        finally:
            clear_session_vars(tokens)
        checks["unmatched_reasoning_prefix_is_not_removed_by_header_or_regex"] = True

        event, turn, tokens = await start()
        try:
            await usage(turn, "Known reasoning", body)
            decorated = project("Known reasoning", body)
            with patch.object(
                GatewayTurnPersistenceMixin, "_hmwa_prepend_reasoning", side_effect=RuntimeError("changed"),
            ):
                assert (await adapter.send(source.chat_id, decorated, metadata={"notify": True})).success
            assert answers(turn) == [decorated]
            await adapter.on_processing_complete(event, ProcessingOutcome.SUCCESS)
        finally:
            clear_session_vars(tokens)
        checks["unavailable_host_projection_preserves_reply_instead_of_failing_delivery"] = True

        event, turn, tokens = await start()
        try:
            decorated = project("Late reasoning", "Final approved body with media <image:path>")
            await adapter.send(source.chat_id, decorated, metadata={"notify": True})
            assert answers(turn) == [decorated], "Unproven text must not be discarded"
            await usage(turn, "Late reasoning", "Final approved body with media <image:path>")
            assert answers(turn) == ["Final approved body with media <image:path>"]
            assert turn.answer == "Final approved body with media <image:path>"
            await adapter.on_processing_complete(event, ProcessingOutcome.SUCCESS)
        finally:
            clear_session_vars(tokens)
        checks["late_authoritative_observer_repairs_existing_snapshot_without_another_send"] = True

        event, turn, tokens = await start()
        try:
            await adapter.send(source.chat_id, project("Old reasoning", "Old approved body"),
                               metadata={"expect_edits": True})
            await adapter.bridge.observe("start", turn.session_key, {"api_call_count": 2})
            await usage(turn, "New reasoning", "New approved body", 2)
            await adapter.send(source.chat_id, project("New reasoning", "New approved body"), metadata={"notify": True})
            await usage(turn, "Old reasoning", "Old approved body")
            assert turn.answer == "New approved body"
            assert answers(turn) == ["Old approved body", "New approved body"]
            await adapter.on_processing_complete(event, ProcessingOutcome.SUCCESS)
        finally:
            clear_session_vars(tokens)
        checks["late_previous_api_projection_repair_cannot_replace_current_final_answer"] = True

        event, turn, tokens = await start()
        try:
            await usage(turn, "Unsent earlier reasoning", "Unsent tool preamble")
            await adapter.bridge.observe("start", turn.session_key, {"api_call_count": 2})
            await usage(turn, "Final iteration reasoning", "Final iteration body", 2)
            await adapter.send(source.chat_id, project("Final iteration reasoning", "Final iteration body"),
                               metadata={"notify": True})
            assert answers(turn) == ["Final iteration body"]
            assert set(turn.answer_segments) == {2}
            assert turn.answer == "Final iteration body"
            await adapter.on_processing_complete(event, ProcessingOutcome.SUCCESS)
        finally:
            clear_session_vars(tokens)
        checks["fresh_final_uses_latest_api_when_earlier_tool_preamble_was_never_transported"] = True
    return checks
