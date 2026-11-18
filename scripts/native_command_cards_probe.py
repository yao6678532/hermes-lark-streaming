"""Real inherited callback dispatch with mocked network and update persistence."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch


def _buttons(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        return ([value] if value.get("tag") == "button" else []) + [
            button for child in value.values() for button in _buttons(child)
        ]
    if isinstance(value, list):
        return [button for child in value for button in _buttons(child)]
    return []


async def command_card_checks(adapter: Any) -> dict[str, bool]:
    from lark_oapi.core.json import JSON
    from plugins.platforms.feishu.adapter import FeishuAdapter, _load_lark_oapi

    from hermes_lark_streaming.native_context import profile_scope
    from hermes_lark_streaming.native_contract import adapter_contract_errors

    assert _load_lark_oapi(), "The native callback SDK must really be importable"
    chat = "command-ui-chat"
    tasks: list[asyncio.Task[Any]] = []
    original_client = adapter._client
    old_pickers, old_updates = dict(adapter._choice_picker_state), dict(adapter._update_prompt_state)
    apply = AsyncMock(return_value=None)
    network = AsyncMock(
        return_value=SimpleNamespace(
            code=0,
            success=lambda: True,
            data=SimpleNamespace(message_id="command-ui-message"),
        )
    )
    checks: dict[str, bool] = {}

    def submit(_loop: Any, coro: Any) -> bool:
        tasks.append(asyncio.create_task(coro))
        return True

    def click(payload: dict[str, Any], *, user: str = "owner", target: str = chat) -> Any:
        event = SimpleNamespace(
            operator=SimpleNamespace(open_id=user),
            context=SimpleNamespace(open_chat_id=target),
            action=SimpleNamespace(value=payload),
        )
        return adapter._on_card_action_trigger(SimpleNamespace(event=event))

    async def drain() -> None:
        if tasks:
            await asyncio.gather(*tasks)
            tasks.clear()

    try:
        adapter._client = object()
        with (
            patch.object(adapter, "_loop", asyncio.get_running_loop()),
            patch.object(adapter, "_feishu_send_with_retry", new=network),
            patch.object(adapter, "_submit_on_loop", side_effect=submit),
            patch.object(
                adapter, "_is_interactive_operator_authorized", side_effect=lambda user, **_kw: user == "owner"
            ),
            patch.object(adapter, "_get_cached_sender_name", return_value="Owner"),
            patch.object(adapter, "_write_update_prompt_response") as persist,
        ):
            choices = [
                {"label": f"{'✓ ' if i == 3 else ''}Level {i}", "value": f"value-{i}", "is_current": i == 3}
                for i in range(11)
            ]
            sent = await adapter.send_choice_picker(chat, "Reasoning\nOriginal status", choices, "ui-session", apply)
            assert sent.success
            pending = json.loads(network.await_args.kwargs["payload"])
            assert pending["schema"] == "2.0"
            buttons = _buttons(pending)
            assert len(buttons) == 11 and [b["value"]["hermes_choice_picker_action"] for b in buttons] == list(
                map(str, range(11))
            )
            assert buttons[3]["type"] == "primary" and all(b["width"] == "fill" for b in buttons)
            checks["native_choice_initial_schema_labels_order_and_current_style"] = True
            payload = buttons[2]["value"]
            ident = payload["picker_id"]
            for kwargs in ({"user": "intruder"}, {"target": "another-chat"}):
                assert getattr(click(payload, **kwargs), "card", None) is None
                assert ident in adapter._choice_picker_state
            assert getattr(click({**payload, "hermes_choice_picker_action": "999"}), "card", None) is None
            assert not tasks and not apply.called
            checks["native_choice_operator_chat_and_invalid_index_checks_preserved"] = True
            resolved = click(payload)
            wire = json.loads(JSON.marshal(resolved))
            assert wire["card"]["data"]["schema"] == "2.0"
            assert not _buttons(wire["card"]["data"]) and "Level 2" in json.dumps(wire)
            assert getattr(click(payload), "card", None) is None
            await drain()
            apply.assert_awaited_once_with(chat, "value-2")
            checks["native_choice_resolved_sdk_schema_and_exactly_once_applier"] = True
            # Rejected scheduling must retain the host's pending state and not leak a coroutine.
            await adapter.send_choice_picker(chat, "Fast", choices[:2], "ui-session", apply)
            retry_payload = _buttons(json.loads(network.await_args.kwargs["payload"]))[0]["value"]

            def reject(_loop: Any, coro: Any) -> bool:
                coro.close()
                return False

            with patch.object(adapter, "_submit_on_loop", side_effect=reject):
                assert getattr(click(retry_payload), "card", None) is None
            assert retry_payload["picker_id"] in adapter._choice_picker_state
            checks["native_choice_failed_scheduling_keeps_pending_state"] = True
            for answer in ("y", "n"):
                assert (
                    await adapter.send_update_prompt(
                        chat, "Original update question", default="n", session_key="ui-session"
                    )
                ).success
                pending_update = json.loads(network.await_args.kwargs["payload"])
                assert pending_update["schema"] == "2.0" and "Original update question" in json.dumps(pending_update)
                controls = _buttons(pending_update)
                assert [b["value"]["hermes_update_prompt_action"] for b in controls] == ["y", "n"]
                assert [b["type"] for b in controls] == ["primary", "danger"]
                payload = next(b["value"] for b in controls if b["value"]["hermes_update_prompt_action"] == answer)
                ident = payload["update_prompt_id"]
                for kwargs in ({"user": "intruder"}, {"target": "another-chat"}):
                    assert getattr(click(payload, **kwargs), "card", None) is None
                    assert ident in adapter._update_prompt_state
                assert getattr(click({**payload, "hermes_update_prompt_action": "invalid"}), "card", None) is None
                resolved = click(payload)
                data = json.loads(JSON.marshal(resolved))["card"]["data"]
                assert data["schema"] == "2.0" and not _buttons(data)
                assert data["header"]["template"] == ("green" if answer == "y" else "red")
                # The inherited resolver owns the race; two clicks may be queued but only one writes.
                click(payload)
                await drain()
                assert ident not in adapter._update_prompt_state
                assert getattr(click(payload), "card", None) is None
            assert [call.args[0] for call in persist.call_args_list] == ["y", "n"]
            checks["native_update_yes_no_initial_and_resolved_style"] = True
            checks["native_update_permissions_and_duplicate_clicks_preserved"] = True
            # A foreign thread/profile context must not select another profile's style.
            other = adapter._profile_home / "foreign-profile"
            other.mkdir(exist_ok=True)
            (other / "config.yaml").write_text("streaming: {enabled: false}\n")
            with profile_scope(other):
                assert adapter._picker_card("Choice", "blue", "Body", actions=[])["schema"] == "2.0"
            checks["command_card_style_uses_owning_profile_context"] = True
            # streaming.enabled is a startup-cached setting. Supply the config a
            # newly constructed disabled adapter would read, rather than assume
            # editing disk enables a hot toggle that the plugin never promised.
            raw = deepcopy(adapter.cards._cfg._load())
            raw["streaming"]["enabled"] = False
            with patch.object(adapter.cards._cfg, "_raw", raw):
                assert adapter._picker_card("Choice", "blue", "Body", actions=[]) == FeishuAdapter._picker_card(
                    "Choice", "blue", "Body", actions=[]
                )
                assert adapter._build_update_prompt_card(
                    prompt="Question", default="n", prompt_id=9
                ) == FeishuAdapter._build_update_prompt_card(prompt="Question", default="n", prompt_id=9)
                assert adapter._build_resolved_update_prompt_card(
                    answer="n", user_name="Owner"
                ) == FeishuAdapter._build_resolved_update_prompt_card(answer="n", user_name="Owner")
            checks["disabled_streaming_retains_builtin_command_card_json"] = True
            assert not adapter_contract_errors(FeishuAdapter)
            with patch.object(FeishuAdapter, "_picker_card", new=None):
                assert "FeishuAdapter._picker_card missing" in adapter_contract_errors(FeishuAdapter)
            checks["command_card_builder_contract_detects_host_removal"] = True
            original_builder = FeishuAdapter._picker_card

            def instance_builder(self: Any, header: str, template: str, body: str, *, actions: Any = None) -> Any:
                return original_builder(header, template, body, actions=actions)

            with patch.object(FeishuAdapter, "_picker_card", new=instance_builder):
                assert not adapter_contract_errors(FeishuAdapter)
                assert adapter._picker_card("Choice", "blue", "Body", actions=[])["schema"] == "2.0"
            checks["command_card_builder_accepts_compatible_instance_binding"] = True
        return checks
    finally:
        await drain()
        adapter._client = original_client
        adapter._choice_picker_state.clear()
        adapter._choice_picker_state.update(old_pickers)
        adapter._update_prompt_state.clear()
        adapter._update_prompt_state.update(old_updates)
