"""Authoritative native picker results update their own message, not a new reply."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch


async def choice_result_checks(adapter: Any) -> dict[str, bool]:
    from gateway.run import GatewayRunner
    from lark_oapi.core.json import JSON
    from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger

    from hermes_lark_streaming.native_context import profile_scope

    original_client = adapter._client
    old_state = dict(adapter._choice_picker_state)
    tasks: list[asyncio.Task[Any]] = []
    patched: list[tuple[str, dict[str, Any]]] = []
    created: list[str] = []
    checks: dict[str, bool] = {}
    extra = AsyncMock()

    def patch_message(request: Any) -> Any:
        # These are actual SDK request objects, serialized as the SDK sends them.
        wire = json.loads(JSON.marshal(request.request_body))
        patched.append((request.message_id, json.loads(wire["content"])))
        return SimpleNamespace(success=lambda: True)

    patch_api = Mock(side_effect=patch_message)
    client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(patch=patch_api))))

    async def create(**_kw: Any) -> Any:
        message_id = f"choice-result-{len(created)}"
        created.append(message_id)
        return SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id=message_id))

    def schedule(_loop: Any, coro: Any) -> bool:
        tasks.append(asyncio.create_task(coro))
        return True

    async def drain() -> None:
        if tasks:
            await asyncio.gather(*tasks)
            tasks.clear()

    async def choose(callback: Any, *, value: str = "high", chat: str = "choice-result-chat") -> tuple[str, Any]:
        sent = await adapter.send_choice_picker(
            chat, "🧠 Reasoning\nOld scope: global\nPlease choose:",
            [{"label": "High", "value": value, "is_current": False}], "choice-result-session", callback,
        )
        assert sent.success
        ident = next(key for key, state in adapter._choice_picker_state.items()
                     if state["message_id"] == sent.message_id)
        data = P2CardActionTrigger({"event": {
            "operator": {"open_id": "owner"}, "context": {"open_chat_id": chat},
            "action": {"tag": "button", "value": {"hermes_choice_picker_action": "0", "picker_id": ident}},
        }})
        return sent.message_id, adapter._on_card_action_trigger(data)

    try:
        adapter._client = client
        with (
            patch.object(adapter, "_loop", asyncio.get_running_loop()),
            patch.object(adapter, "_submit_on_loop", side_effect=schedule),
            patch.object(adapter, "_feishu_send_with_retry", new=AsyncMock(side_effect=create)),
            patch.object(adapter, "_run_blocking", new=AsyncMock(side_effect=lambda fn, *args: fn(*args))),
            patch.object(adapter, "send", new=extra),
            patch.object(adapter, "_is_interactive_operator_authorized", return_value=True),
            patch.object(adapter, "_get_cached_sender_name", return_value="ou_should_not_appear"),
        ):
            # Use the real host setting applier, with only its write/agent edges
            # mocked. No config file or live session is changed by the probe.
            host = SimpleNamespace(_set_reasoning_override=Mock(), _save_gateway_config_key=Mock())
            with patch("gateway.session_setting_commands.local_live_for_route", return_value=None):
                text = GatewayRunner._apply_reasoning_selection(host, "s", "feishu", "high")
            host._set_reasoning_override.assert_called_once()
            host._save_gateway_config_key.assert_not_called()
            callback = AsyncMock(return_value=text)
            message, ack = await choose(callback)
            assert getattr(ack, "card", None) is None
            await drain()
            assert patched[-1][0] == message
            card = patched[-1][1]
            assert card["body"]["elements"][0]["content"] == text
            assert all(node["tag"] == "markdown" for node in card["body"]["elements"])
            assert "Old scope" not in json.dumps(card) and "ou_should_not_appear" not in json.dumps(card)
            assert "Please choose" not in json.dumps(card)
            callback.assert_awaited_once_with("choice-result-chat", "high")
            extra.assert_not_awaited()
            checks["real_reasoning_applier_scope_and_timing_replace_old_snapshot_in_same_message"] = True
            checks["successful_choice_has_no_duplicate_confirmation_or_sync_snapshot_race"] = True

            # A late result for an earlier picker must still edit that earlier
            # message; it must never target the latest card in this chat.
            entered, release = asyncio.Event(), asyncio.Event()

            async def delayed(_chat: str, _value: str) -> str:
                entered.set()
                await release.wait()
                return "Earlier setting result"

            earlier, ack = await choose(delayed)
            await entered.wait()
            later, _ack = await choose(AsyncMock(return_value="Later setting result"))
            release.set()
            await drain()
            results = {message_id: c["body"]["elements"][0]["content"] for message_id, c in patched}
            assert results[earlier] == "Earlier setting result" and results[later] == "Later setting result"
            assert getattr(ack, "card", None) is None
            checks["late_choice_result_edits_its_own_message_and_ack_cannot_restore_old_body"] = True

            callback = AsyncMock(side_effect=RuntimeError("scripted setting failure"))
            message, _ = await choose(callback)
            await drain()
            assert patched[-1][0] == message and patched[-1][1]["header"]["template"] == "red"
            assert "scripted setting failure" in patched[-1][1]["body"]["elements"][0]["content"]
            extra.assert_not_awaited()
            checks["application_exception_is_visible_in_original_card_without_success_claim"] = True

            for failure in (SimpleNamespace(success=lambda: False), OSError("scripted PATCH failure")):
                callback = AsyncMock(return_value="Actual setting result")
                extra.reset_mock()
                patch_api.side_effect = failure if isinstance(failure, Exception) else None
                patch_api.return_value = failure
                try:
                    await choose(callback)
                    await drain()
                finally:
                    patch_api.side_effect = patch_message
                callback.assert_awaited_once()
                extra.assert_awaited_once_with("choice-result-chat", "Actual setting result", metadata=None)
            checks["card_rejection_or_network_failure_falls_back_once_without_reapplying_setting"] = True

            async def hanging_patch(_fn: Any, *_args: Any) -> None:
                await asyncio.Event().wait()

            callback = AsyncMock(return_value="Timeout result")
            extra.reset_mock()
            before = len(patched)
            with (
                patch("hermes_lark_streaming.native_adapter.CHOICE_RESULT_TIMEOUT_SEC", 0),
                patch.object(adapter, "_run_blocking", new=AsyncMock(side_effect=hanging_patch)),
            ):
                await choose(callback)
                await drain()
            assert len(patched) == before
            callback.assert_awaited_once()
            extra.assert_awaited_once_with("choice-result-chat", "Timeout result", metadata=None)
            checks["bounded_choice_result_timeout_keeps_one_confirmation_without_reapplying"] = True

            extra.reset_mock()
            entered, release = asyncio.Event(), asyncio.Event()
            before = len(patched)
            await choose(delayed)
            await entered.wait()
            adapter.stopping = True
            release.set()
            await drain()
            assert len(patched) == before and not extra.called
            adapter.stopping = False
            checks["shutdown_after_application_started_does_not_schedule_new_result_writes"] = True

            # Profile ownership is retained even when a callback thread was
            # entered under a different HERMES_HOME override.
            with profile_scope(adapter._profile_home / "foreign-result-profile"):
                callback = AsyncMock(return_value="Owned profile result")
                await choose(callback)
                await drain()
            assert patched[-1][1]["body"]["elements"][0]["content"] == "Owned profile result"
            checks["choice_result_presentation_keeps_owning_profile"] = True

            raw = deepcopy(adapter.cards._cfg._load())
            raw["streaming"]["enabled"] = False
            before = len(patched)
            extra.reset_mock()
            with patch.object(adapter.cards._cfg, "_raw", raw):
                _message, ack = await choose(AsyncMock(return_value="Native disabled result"))
                assert getattr(ack, "card", None) is not None
                await drain()
            assert len(patched) == before
            extra.assert_awaited_once_with("choice-result-chat", "Native disabled result", metadata=None)
            checks["disabled_plugin_retains_original_inline_snapshot_and_native_confirmation"] = True
        return checks
    finally:
        adapter.stopping = False
        await drain()
        adapter._client = original_client
        adapter._choice_picker_state.clear()
        adapter._choice_picker_state.update(old_state)
