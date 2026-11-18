"""Command-card presentation preserves native content and callback contracts."""

from copy import deepcopy

import pytest

from hermes_lark_streaming.cardkit.interaction_builder import restyle_command_card


def buttons(value):
    if isinstance(value, dict):
        if value.get("tag") == "button":
            yield value
        for child in value.values():
            yield from buttons(child)
    elif isinstance(value, list):
        for child in value:
            yield from buttons(child)


def native_card(count=2, template="blue"):
    return {
        "config": {"wide_screen_mode": True, "future_config": "keep"},
        "header": {"title": {"tag": "plain_text", "content": "Native title"}, "template": template},
        "elements": [
            {"tag": "markdown", "content": "All original text 中文😀\n```\nfull details\n```"},
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": f"✓ label-{i} " + "长" * 60},
                        "type": "primary" if i == 0 else "default",
                        "value": {"hermes_choice_picker_action": str(i), "picker_id": 7, "future": {"keep": i}},
                    }
                    for i in range(count)
                ],
            },
        ],
        "future_metadata": {"unchanged": True},
    }


@pytest.mark.parametrize("count", [1, 2, 5, 11])
def test_choice_layout_preserves_every_native_button_value_label_and_selection(count):
    original = native_card(count)
    before = deepcopy(original)
    result = restyle_command_card(original, status="pending")
    assert original == before
    assert result["schema"] == "2.0" and "elements" not in result
    assert result["config"]["update_multi"] is True
    assert result["config"]["future_config"] == "keep"
    assert result["future_metadata"] == original["future_metadata"]
    assert result["header"]["title"] == original["header"]["title"]
    assert result["body"]["elements"][0]["content"] == original["elements"][0]["content"]
    actual, expected = list(buttons(result)), list(buttons(original))
    assert len(actual) == len(expected) == count
    for a, e in zip(actual, expected, strict=True):
        assert a["value"] == e["value"] and a["value"] is not e["value"]
        assert a["text"] == e["text"] and a["type"] == e["type"]
        assert a["width"] == "fill"
    rows = result["body"]["elements"][1:]
    assert len(rows) == (count + 1) // 2
    assert all(1 <= len(row["columns"]) <= 2 and row["flex_mode"] == "stretch" for row in rows)
    assert all(column["width"] == "weighted" for row in rows for column in row["columns"])


@pytest.mark.parametrize(
    ("status", "template", "label"),
    [
        ("selected", "green", "已选择"),
        ("confirmed", "green", "已确认"),
        ("cancelled", "red", "已取消"),
        ("processed", "blue", "处理结果"),
        ("failed", "red", "处理失败"),
    ],
)
def test_resolved_cards_keep_native_words_without_resurrecting_buttons(status, template, label):
    original = native_card(0, template)
    original["elements"].pop()
    result = restyle_command_card(original, status=status)
    assert not list(buttons(result))
    assert result["header"]["template"] == template
    assert result["header"]["text_tag_list"][-1]["text"]["i18n_content"]["zh_cn"] == label
    assert result["body"]["elements"][0]["content"] == original["elements"][0]["content"]


def test_update_prompt_retains_exact_yes_no_actions_and_semantic_button_types():
    original = native_card(template="orange")
    for button, answer, style in zip(buttons(original), ("y", "n"), ("primary", "danger"), strict=True):
        button["value"] = {"hermes_update_prompt_action": answer, "update_prompt_id": 9}
        button["type"] = style
    result = restyle_command_card(original, status="pending")
    assert [b["value"] for b in buttons(result)] == [b["value"] for b in buttons(original)]
    assert [b["type"] for b in buttons(result)] == ["primary", "danger"]
    assert result["header"]["text_tag_list"][-1]["text"]["i18n_content"]["zh_cn"] == "待确认"


@pytest.mark.parametrize(
    "component", [{"tag": "form", "elements": []}, {"tag": "action", "actions": [{"tag": "select_static"}]}]
)
def test_unknown_host_components_fall_back_without_losing_anything(component):
    original = native_card()
    original["elements"].append(component)
    before = deepcopy(original)
    assert restyle_command_card(original, status="pending") is original
    assert original == before


def picker_card(count=11):
    card = native_card(count)
    for button in buttons(card):
        button["value"]["future"] = {"shared": True}
    return card


@pytest.mark.parametrize("count", [4, 5, 11])
def test_many_finite_choices_use_one_dropdown_without_other_inputs_or_buttons(count):
    original = picker_card(count)
    before = deepcopy(original)
    card = restyle_command_card(original, status="pending", compact_choices=True)
    assert original == before
    assert not list(buttons(card))
    body = card["body"]["elements"]
    assert [node["tag"] for node in body] == ["markdown", "select_static"]
    dropdown = body[-1]
    assert dropdown["initial_option"] == "0" and dropdown["width"] == "fill"
    expected = list(buttons(original))
    assert [o["value"] for o in dropdown["options"]] == [b["value"]["hermes_choice_picker_action"] for b in expected]
    assert [o["text"] for o in dropdown["options"]] == [b["text"] for b in expected]
    assert dropdown["behaviors"] == [{"type": "callback", "value": {
        "picker_id": 7, "future": {"shared": True}, "hermes_choice_picker_action": "hls_select",
    }}]
    assert body[0]["content"] == original["elements"][0]["content"]


@pytest.mark.parametrize("count", [1, 2, 3])
def test_small_finite_choices_remain_direct_buttons(count):
    original = picker_card(count)
    card = restyle_command_card(original, status="pending", compact_choices=True)
    assert len(list(buttons(card))) == count
    assert not any(node["tag"] == "select_static" for node in card["body"]["elements"])


@pytest.mark.parametrize("change", ["confirm", "different_payload", "unknown_index", "multiple_current", "link"])
def test_semantics_that_cannot_be_represented_in_dropdown_retain_buttons(change):
    original = picker_card()
    first = next(buttons(original))
    if change == "confirm":
        first["confirm"] = {"title": {"tag": "plain_text", "content": "Are you sure?"}}
    elif change == "different_payload":
        first["value"]["future"] = {"different": True}
    elif change == "unknown_index":
        first["value"]["hermes_choice_picker_action"] = "other"
    elif change == "multiple_current":
        list(buttons(original))[1]["type"] = "primary"
    else:
        first["url"] = "https://example.com"
    card = restyle_command_card(original, status="pending", compact_choices=True)
    assert len(list(buttons(card))) == 11
    assert {k: v for k, v in next(buttons(card)).items() if k != "width"} == first


def test_dropdown_without_current_choice_has_placeholder_and_no_initial_selection():
    original = picker_card()
    for button in buttons(original):
        button["type"] = "default"
    dropdown = restyle_command_card(original, status="pending", compact_choices=True)["body"]["elements"][-1]
    assert dropdown["tag"] == "select_static" and "initial_option" not in dropdown
    assert dropdown["placeholder"]["i18n_content"]["zh_cn"] == "选择一个选项"
