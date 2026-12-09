"""Real inherited callback dispatch with mocked network and update persistence."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch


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
    from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger

    from hermes_lark_streaming.native_context import profile_scope
    from hermes_lark_streaming.native_contract import adapter_contract_errors

    builtin = adapter._feishu
    FeishuAdapter = builtin.FeishuAdapter
    assert builtin._load_lark_oapi(), "The native callback SDK must really be importable"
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
    patch_card = Mock(return_value=SimpleNamespace(success=lambda: True))

    def submit(_loop: Any, coro: Any) -> bool:
        tasks.append(asyncio.create_task(coro))
        return True

    def click(
        payload: dict[str, Any], *, user: str = "owner", target: str = chat,
        option: Any = None, tag: str = "select_static",
    ) -> Any:
        # Use the real SDK model so action.option survives exactly as it does
        # for long-connection callbacks, rather than injecting a button index.
        data = P2CardActionTrigger({"event": {
            "operator": {"open_id": user}, "context": {"open_chat_id": target},
            "action": {"value": payload, "option": option, "tag": tag},
        }})
        return adapter._on_card_action_trigger(data)

    async def drain() -> None:
        if tasks:
            await asyncio.gather(*tasks)
            tasks.clear()

    try:
        messages = SimpleNamespace(patch=patch_card)
        adapter._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=messages)))
        with (
            patch.object(adapter, "_loop", asyncio.get_running_loop()),
            patch.object(adapter, "_feishu_send_with_retry", new=network),
            patch.object(adapter, "_submit_on_loop", side_effect=submit),
            patch.object(adapter, "_run_blocking", new=AsyncMock(side_effect=lambda fn, *args: fn(*args))),
            patch.object(adapter, "send", new=AsyncMock()) as extra_send,
            patch.object(
                adapter, "_is_sender_authorized", side_effect=lambda user, *_args: user == "owner"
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
            assert [node["tag"] for node in pending["body"]["elements"]] == ["markdown", "select_static"]
            select = pending["body"]["elements"][-1]
            assert select["initial_option"] == "3" and select["width"] == "fill"
            assert [o["value"] for o in select["options"]] == list(map(str, range(11)))
            assert "Level 3" in select["options"][3]["text"]["content"]
            assert "Original status" in pending["body"]["elements"][0]["content"]
            checks["native_choice_dropdown_labels_order_current_value_and_no_extra_controls"] = True
            payload = select["behaviors"][0]["value"]
            ident = payload["picker_id"]
            for kwargs in ({"user": "intruder"}, {"target": "another-chat"}):
                assert getattr(click(payload, option="2", **kwargs), "card", None) is None
                assert ident in adapter._choice_picker_state
            for invalid in (None, "", "999", "-1", "02", "2.0", "\uff12", 2, True, ["2"], "9" * 10000):
                assert getattr(click(payload, option=invalid), "card", None) is None
                assert ident in adapter._choice_picker_state
            assert getattr(click(payload, option="2", tag="button"), "card", None) is None
            for invalid_id in (None, "1", True, [], {}):
                assert getattr(click({**payload, "picker_id": invalid_id}, option="2"), "card", None) is None
            assert not tasks and not apply.called
            checks["native_choice_operator_chat_and_invalid_index_checks_preserved"] = True
            checks["dropdown_malformed_or_noncanonical_option_fails_without_claiming_state"] = True
            original_payload = deepcopy(payload)
            resolved = click(payload, option="2")
            wire = json.loads(JSON.marshal(resolved))
            assert "card" not in wire
            assert payload == original_payload
            assert getattr(click(payload, option="2"), "card", None) is None
            await drain()
            card = json.loads(patch_card.call_args.args[0].request_body.content)
            assert card["schema"] == "2.0" and not _buttons(card) and "Level 2" in json.dumps(card)
            assert not any(n["tag"] == "select_static" for n in card["body"]["elements"])
            extra_send.assert_not_awaited()
            apply.assert_awaited_once_with(chat, "value-2")
            checks["native_choice_resolved_sdk_schema_and_exactly_once_applier"] = True
            # HTTP callbacks carry the same option separately from value.
            await adapter.send_choice_picker(chat, "Fast", choices[:4], "ui-session", apply)
            select = json.loads(network.await_args.kwargs["payload"])["body"]["elements"][-1]
            payload = select["behaviors"][0]["value"]
            webhook = {"event": {
                "operator": {"open_id": "owner"}, "context": {"open_chat_id": chat},
                "action": {"value": payload, "option": "0", "tag": "select_static"},
            }}
            assert adapter._on_webhook_card_action(webhook) == {}
            assert adapter._on_webhook_card_action(webhook) == {}
            await drain()
            assert apply.await_args.args == (chat, "value-0")
            checks["native_dropdown_webhook_zero_option_and_duplicate_settlement"] = True
            # A later picker invalidates the old one, without a plugin state map.
            await adapter.send_choice_picker(chat, "Reasoning", choices, "ui-session", apply)
            stale = json.loads(network.await_args.kwargs["payload"])["body"]["elements"][-1]["behaviors"][0]["value"]
            await adapter.send_choice_picker(chat, "Fast", choices[:4], "ui-session", apply)
            assert getattr(click(stale, option="1"), "card", None) is None
            assert not tasks
            checks["superseded_dropdown_cannot_apply_to_new_picker"] = True
            # Rejected scheduling must retain the host's pending state and not leak a coroutine.
            pending_retry = json.loads(network.await_args.kwargs["payload"])
            retry_payload = pending_retry["body"]["elements"][-1]["behaviors"][0]["value"]

            def reject(_loop: Any, coro: Any) -> bool:
                coro.close()
                return False

            with patch.object(adapter, "_submit_on_loop", side_effect=reject):
                assert getattr(click(retry_payload, option="1"), "card", None) is None
            assert retry_payload["picker_id"] in adapter._choice_picker_state
            checks["native_choice_failed_scheduling_keeps_pending_state"] = True
            # Existing button cards remain usable across the deployment.
            await adapter.send_choice_picker(chat, "Two choices", choices[:2], "ui-session", apply)
            controls = _buttons(json.loads(network.await_args.kwargs["payload"]))
            assert len(controls) == 2
            assert getattr(click(controls[1]["value"], tag="button"), "card", None) is None
            await drain()
            assert apply.await_args.args == (chat, "value-1")
            checks["small_choice_and_previous_native_button_callbacks_remain_compatible"] = True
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
            assert not adapter_contract_errors(FeishuAdapter, builtin)
            with patch.object(FeishuAdapter, "_picker_card", new=None):
                assert "FeishuAdapter._picker_card missing" in adapter_contract_errors(FeishuAdapter, builtin)
            with patch.object(FeishuAdapter, "_handle_choice_picker_card_action", new=None):
                missing = "FeishuAdapter._handle_choice_picker_card_action missing"
                assert missing in adapter_contract_errors(FeishuAdapter, builtin)
            with patch.object(FeishuAdapter, "_apply_choice_picker_selection", new=None):
                missing = "FeishuAdapter._apply_choice_picker_selection missing"
                assert missing in adapter_contract_errors(FeishuAdapter, builtin)
            checks["command_card_builder_contract_detects_host_removal"] = True
            original_builder = FeishuAdapter._picker_card

            def instance_builder(self: Any, header: str, template: str, body: str, *, actions: Any = None) -> Any:
                return original_builder(header, template, body, actions=actions)

            with patch.object(FeishuAdapter, "_picker_card", new=instance_builder):
                assert not adapter_contract_errors(FeishuAdapter, builtin)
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
