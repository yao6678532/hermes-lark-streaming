"""App-originated messaging turns: real hooks, transport, ledger and existing cards."""
from __future__ import annotations

import asyncio
import itertools
import json
from typing import Any
from unittest.mock import AsyncMock, patch


async def viewer_card_checks(adapter: Any, provider: Any) -> dict[str, bool]:
    from gateway.config import Platform
    from gateway.platforms.base import SendResult
    from gateway.platforms.event import MessageEvent
    from gateway.run_turn_persistence import GatewayTurnPersistenceMixin
    from gateway.session import SessionSource
    from gateway.session_authority import LiveSession
    from gateway.session_context import clear_session_vars, set_session_vars
    from gateway.session_ingress import deliver_response, viewer_turn
    from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig
    from hermes_cli.lifecycle import invoke_hook
    from openai.types.chat import ChatCompletion
    from plugins.platforms.feishu.adapter import FeishuAdapter
    from run_agent import AIAgent

    from hermes_lark_streaming.agent_status import conversation_key
    from hermes_lark_streaming.native_adapter import _processing_turn
    from hermes_lark_streaming.streaming.segments import SegmentType

    checks: dict[str, bool] = {}
    seq = itertools.count()
    native = AsyncMock(return_value=SendResult(success=True, message_id="viewer-native-fallback"))
    projection = GatewayTurnPersistenceMixin()
    projection._show_reasoning = True
    client = adapter.cards._client
    obligations: list[bool] = []

    async def recorded(*_a: Any, **_kw: Any) -> str:
        obligations.append(False)
        return "offline-viewer-obligation"

    async def settled(_ident: Any, result: Any, *_a: Any) -> None:
        obligations[-1] = result.success

    def make() -> tuple[Any, Any, str]:
        number = next(seq)
        source = SessionSource(platform=Platform.FEISHU, chat_id=f"viewer-chat-{number}", user_id="owner",
                               message_id="om_old_feishu_message", thread_id="om_topic_root" if number == 0 else None)
        event = MessageEvent(text="Offline app continuation", message_id=f"app-admission-{number}", source=source)
        key = adapter._event_session_key(event)
        live = LiveSession(source, key)
        live.event_stream.execution = {"authority_epoch": "offline-epoch", "execution_generation": number + 1,
                                       "admission_id": event.message_id}
        return event, live, key

    def bind(event: Any, live: Any, key: str) -> tuple[Any, Any, Any]:
        # Deliberately leave HERMES_SESSION_MESSAGE_ID naming the OLD Feishu
        # source. Only the trusted running admission may supply this turn's id.
        tokens = set_session_vars(platform="feishu", chat_id=event.source.chat_id, session_key=key,
                                  session_id=f"physical-{event.message_id}", message_id=event.source.message_id,
                                  turn_event=event)
        return tokens, viewer_turn.set(live), _processing_turn.set(None)

    def unbind(tokens: Any) -> None:
        clear_session_vars(tokens[0])
        viewer_turn.reset(tokens[1])
        _processing_turn.reset(tokens[2])

    def ids(event: Any) -> dict[str, str]:
        return {"session_id": f"physical-{event.message_id}", "turn_id": f"turn-{event.message_id}",
                "platform": "feishu", "model": "offline-app-model"}

    def card(event: Any) -> dict[str, Any]:
        ref = adapter.cards._agent_status_manager.registry.get(conversation_key(event.source.chat_id))
        assert ref is not None and ref.finalized and ref.card_snapshot
        return ref.card_snapshot

    with patch.object(FeishuAdapter, "send", new=native), \
            patch.object(adapter, "_record_delivery_obligation", new=recorded), \
            patch.object(adapter, "_finalize_delivery_obligation", new=settled):
        # Reproduce the app path: NO on_processing_start or on_processing_complete.
        # The actual agent's hooks cross worker threads, then settled delivery
        # runs after all execution ContextVars have been cleared.
        event, live, key = make()
        tokens = bind(event, live, key)
        agent = AIAgent(model="gpt-4.1-mini", provider="openai", api_mode="chat_completions",
                        base_url="https://offline.invalid/v1", api_key="offline", enabled_toolsets=["memory"],
                        max_iterations=3, quiet_mode=True, skip_context_files=True,
                        skip_background_review=True, session_id=f"physical-{event.message_id}", platform="feishu")
        thought, body = "Reasoning before the app tool 中文", "Final app continuation answer 中文 😀"
        call = {"id": "app-tool", "type": "function", "function": {
            "name": "memory", "arguments": json.dumps({"action": "add", "target": "memory",
                                                        "content": "offline app card contract"})}}
        for msg, finish in (({"role": "assistant", "content": None, "reasoning_content": thought,
                             "tool_calls": [call]}, "tool_calls"),
                            ({"role": "assistant", "content": body}, "stop")):
            provider.REPLIES.append(ChatCompletion.model_validate({
                "id": "offline-app", "object": "chat.completion", "created": 0, "model": "gpt-4.1-mini",
                "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}}))
        try:
            result = await asyncio.to_thread(agent.run_conversation, event.text)
            await adapter.bridge.drain()
            turn = adapter.bridge.messages.get(event.message_id)
            assert turn is not None and turn.viewer, "App admission did not establish a card turn"
            assert turn.anchor_id == "om_topic_root" and turn.message_id != event.source.message_id
            assert turn.usage and turn.requests
            assert any(s.type == SegmentType.TOOL for s in adapter.cards._sessions[event.message_id].active_segments())
        finally:
            unbind(tokens)
            agent.release_clients()
        assert await deliver_response(adapter, event, key,
                                      projection._hmwa_prepend_reasoning(result, body, event.source, False))
        shown = json.dumps(card(event), ensure_ascii=False)
        assert body in shown and shown.count(thought) == 1, shown
        assert event.message_id not in adapter.bridge.messages and key not in adapter.bridge.turns
        native.assert_not_awaited()
        assert obligations == [True], "Ledger succeeded before final card confirmation"
        created = client.cardkit_create.await_count
        assert await deliver_response(adapter, event, key, body)
        assert client.cardkit_create.await_count == created and native.await_count == 0
        checks["app_agent_hooks_tool_reasoning_usage_to_existing_card_without_native_processing_hooks"] = True
        checks["app_settled_delivery_binds_exact_admission_after_context_clear_and_keeps_ledger"] = True
        checks["app_topic_anchor_is_distinct_from_admission_and_old_feishu_message_identity"] = True
        checks["app_duplicate_settlement_is_idempotent_and_releases_heavy_turn_state"] = True

        # Final-only host commands have no model hooks. They still use the same
        # card controller; an app admission id is never a Feishu reply target.
        event, _live, key = make()
        before = client.reply_card_by_id.await_count
        assert await deliver_response(adapter, event, key, "App final-only command result")
        assert "App final-only command result" in json.dumps(card(event))
        assert client.reply_card_by_id.await_count == before
        native.assert_not_awaited()
        checks["app_final_only_reply_uses_existing_card_without_invalid_admission_reply_anchor"] = True

        event, _live, key = make()
        assert await deliver_response(adapter, event, key, "App previous turn")
        old = adapter.cards._agent_status_manager.registry.get(conversation_key(event.source.chat_id))
        old_snapshot = json.dumps(old.card_snapshot)
        followup = MessageEvent(text="App followup", message_id=event.message_id + "-next", source=event.source)
        assert await deliver_response(adapter, followup, key, "App new turn")
        newest = adapter.cards._agent_status_manager.registry.get(conversation_key(event.source.chat_id))
        assert old.message_id != newest.message_id and json.dumps(old.card_snapshot) == old_snapshot
        assert "App new turn" in json.dumps(newest.card_snapshot)
        assert (await adapter.edit_message(event.source.chat_id, old.message_id,
                                           "Late old edit", finalize=True)).success
        assert "Late old edit" not in json.dumps(newest.card_snapshot)
        checks["app_consecutive_admissions_create_new_cards_and_late_old_edit_cannot_replace_followup"] = True

        # A host stream may deliver the full answer before the end hook, with
        # no separate final send. Complete it from the confirmed snapshot only.
        event, live, key = make()
        tokens = bind(event, live, key)
        try:
            invoke_hook("pre_api_request", **ids(event), api_call_count=1)
            await adapter.bridge.drain()
            turn = adapter.bridge.messages[event.message_id]
            consumer = GatewayStreamConsumer(adapter, event.source.chat_id,
                                             StreamConsumerConfig(edit_interval=0.01, cursor=""))
            task = asyncio.create_task(consumer.run())
            consumer.on_delta("App streamed final body")
            invoke_hook("post_llm_call", **ids(event), assistant_response="App streamed final body",
                        conversation_history=[{"role": "user", "content": "request"},
                                              {"role": "assistant", "content": "App streamed final body"}])
            invoke_hook("on_session_end", **ids(event), completed=True)
            await adapter.bridge.drain()
            consumer.finish("App streamed final body")
            await asyncio.wait_for(task, 5)
            assert turn.completed and "App streamed final body" in json.dumps(card(event))
        finally:
            unbind(tokens)
        native.assert_not_awaited()
        checks["app_host_stream_completes_card_without_separate_final_send"] = True

        event, live, key = make()
        tokens = bind(event, live, key)
        try:
            invoke_hook("pre_api_request", **ids(event), api_call_count=1)
            await adapter.bridge.drain()
            sent = await adapter.send(event.source.chat_id, "Final before end observer",
                                      metadata={"expect_edits": True})
            invoke_hook("post_llm_call", **ids(event), assistant_response="Final before end observer",
                        conversation_history=[{"role": "user", "content": "request"},
                                              {"role": "assistant", "content": "Final before end observer"}])
            await adapter.bridge.drain()
            invoke_hook("on_session_end", **ids(event), completed=True)
            assert (await adapter.edit_message(event.source.chat_id, sent.message_id,
                                               "Final before end observer", finalize=True)).success
            assert (await adapter.send(event.source.chat_id, "Final before end observer",
                                       metadata={"notify": True})).success
            native.assert_not_awaited()
        finally:
            unbind(tokens)
        checks["app_end_observer_racing_stream_finalize_acknowledges_card_without_native_resend"] = True

        # A stale worker, a detached old conversation and a foreign child may
        # not synthesize an app turn or write another card.
        for mode in ("stale", "detached", "child"):
            event, live, key = make()
            if mode == "stale":
                live.event_stream.execution["admission_id"] = "newer-admission"
            if mode == "detached":
                event.source.detached_route = "agent:default:detached:old"
            tokens = bind(event, live, key)
            try:
                with patch("agent.delegation_context.is_delegated_child_context", return_value=mode == "child"):
                    invoke_hook("pre_api_request", **ids(event), api_call_count=1)
                    await adapter.bridge.drain()
                assert event.message_id not in adapter.bridge.messages and key not in adapter.bridge.turns
            finally:
                unbind(tokens)
        checks["app_stale_claim_detached_route_and_child_cannot_start_card"] = True

        event, live, key = make()
        tokens = bind(event, live, key)
        try:
            invoke_hook("pre_api_request", **ids(event), api_call_count=1)
            await adapter.bridge.drain()
            turn = adapter.bridge.messages[event.message_id]
            await adapter.send(event.source.chat_id, "Visible before detach", metadata={"expect_edits": True})
            event.source.detached_route = "agent:default:detached:now-old"
            invoke_hook("post_llm_call", **ids(event), assistant_response="Private app continuation after detach",
                        conversation_history=[{"role": "assistant",
                                               "content": "Private app continuation after detach"}])
            await adapter.bridge.drain()
            assert turn.completed and event.message_id not in adapter.bridge.messages
            shown = json.dumps(card(event))
            assert "Private app continuation after detach" not in shown
        finally:
            unbind(tokens)
        checks["app_detach_during_execution_closes_old_card_without_leaking_later_app_content"] = True

        # Known CardKit rejection keeps exactly one native final and records
        # the real successful fallback. It must not leave an unfinished turn.
        event, _live, key = make()
        with patch.object(client, "cardkit_create", new=AsyncMock(side_effect=RuntimeError("known rejection"))):
            assert await deliver_response(adapter, event, key, "App fallback final")
        assert native.await_count == 1
        assert event.message_id not in adapter.bridge.messages
        record = adapter.history.get(event.message_id)
        assert record is not None and record.delivered
        assert await deliver_response(adapter, event, key, "App fallback final")
        assert native.await_count == 1
        checks["app_card_creation_rejection_falls_back_once_without_duplicate_settlement"] = True
        # Final-update rejection follows the existing final fallback, with its
        # result returned to the ledger rather than a premature card success.
        event, _live, key = make()
        before = native.await_count
        with patch.object(adapter.cards, "on_completed_wait", new=AsyncMock(return_value=False)):
            assert await deliver_response(adapter, event, key, "App rejected final update")
        assert native.await_count == before + 1 and obligations[-1]
        assert await deliver_response(adapter, event, key, "App rejected final update")
        assert native.await_count == before + 1
        checks["app_final_card_update_failure_reports_one_native_fallback_to_ledger"] = True

        event, _live, key = make()
        long_body = "\n\n".join(f"{index} 完整中文内容与 emoji 😀 " * 70 for index in range(50))
        before = client.reply_card_by_id.await_count
        assert await deliver_response(adapter, event, key, long_body)
        assert client.reply_card_by_id.await_count == before
        assert event.message_id not in adapter.bridge.messages
        checks["app_large_unicode_reply_keeps_card_budget_rollover_without_invalid_reply_targets"] = True

        # A reference may have reached Feishu even when its ACK was lost.
        # Preserve the failed obligation without sending a duplicate text.
        from hermes_lark_streaming.feishu import DeliveryUncertain

        event, _live, key = make()
        before = native.await_count
        with patch.object(client, "send_card_id_to_chat", new=AsyncMock(side_effect=DeliveryUncertain("ACK lost"))):
            assert not await deliver_response(adapter, event, key, "Uncertain app final")
        assert native.await_count == before and obligations[-1] is False
        assert event.message_id not in adapter.bridge.messages
        checks["app_unconfirmed_card_reference_preserves_failed_ledger_without_text_resend"] = True

        # Each profile owns its adapter/controller even for identical chat,
        # admission, session and turn ids. Late edits stay with their own card.
        from gateway.config import PlatformConfig
        from hermes_constants import get_hermes_home

        from hermes_lark_streaming.native_context import profile_scope

        owner_home = get_hermes_home()
        other_home = owner_home / "app-secondary"
        other_home.mkdir()
        (other_home / "config.yaml").write_text((owner_home / "config.yaml").read_text())
        with profile_scope(other_home):
            other = type(adapter)(PlatformConfig(enabled=True,
                                                  extra={"app_id": "other-app", "app_secret": "other-secret"}))
        other.cards._client = client
        other.card_loop = asyncio.get_running_loop()
        other.cards._loop = other.card_loop
        event, live, key = make()
        for target, home, text in ((adapter, owner_home, "First profile app final"),
                                   (other, other_home, "Second profile app final")):
            tokens = bind(event, live, key)
            try:
                with profile_scope(home):
                    from hermes_lark_streaming.native_hooks import observe_end, observe_final, observe_start

                    observe_start(**ids(event), api_call_count=1)
                    observe_final(**ids(event), assistant_response=text,
                                  conversation_history=[{"role": "user", "content": "request"},
                                                        {"role": "assistant", "content": text}])
                    observe_end(**ids(event), completed=True)
                    await target.bridge.drain()
                    assert event.message_id in target.bridge.messages, (str(home), str(target.cards._profile_home),
                                                                         list(target.bridge.messages), ids(event))
            finally:
                unbind(tokens)
            with patch.object(target, "_record_delivery_obligation", new=recorded), \
                    patch.object(target, "_finalize_delivery_obligation", new=settled):
                assert await deliver_response(target, event, key, text)
        first = adapter.cards._agent_status_manager.registry.get(conversation_key(event.source.chat_id))
        second = other.cards._agent_status_manager.registry.get(conversation_key(event.source.chat_id))
        assert first is not second and first.message_id != second.message_id
        assert "First profile app final" in json.dumps(first.card_snapshot)
        assert "Second profile app final" not in json.dumps(first.card_snapshot)
        assert "Second profile app final" in json.dumps(second.card_snapshot)
        checks["app_same_identifiers_across_profiles_keep_distinct_cards_and_final_results"] = True
        # A chat can execute under another profile while retaining the original
        # bot's credential home. Never choose a bot from the runtime home alone.
        from gateway.session_identity import RoutingIdentity

        event, live, key = make()
        event.source._identity = RoutingIdentity("default", "app-secondary", owner_home, other_home)
        tokens = bind(event, live, key)
        try:
            with profile_scope(other_home):
                observe_start(**ids(event), api_call_count=1)
                await adapter.bridge.drain()
                await other.bridge.drain()
            assert event.message_id in adapter.bridge.messages
            assert event.message_id not in other.bridge.messages
        finally:
            unbind(tokens)
        assert await deliver_response(adapter, event, key, "Routed app final via original bot")
        checks["app_runtime_profile_different_from_bot_keeps_pinned_transport_owner"] = True
    return checks
