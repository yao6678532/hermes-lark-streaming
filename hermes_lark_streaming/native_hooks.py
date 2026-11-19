"""Official hook observers, bound to the owning adapter and profile."""

from __future__ import annotations

import asyncio
import json
import logging
import weakref
from typing import Any

ACTIVE: weakref.WeakSet[Any] = weakref.WeakSet()
_logger = logging.getLogger(__name__)


def viewer_input() -> dict[str, Any] | None:
    """Read the executing, authorized app admission; never infer it from a chat id."""
    from agent.delegation_context import is_delegated_child_context  # type: ignore[import-not-found]
    from gateway.session_context import _SESSION_TURN_EVENT, get_session_env  # type: ignore[import-not-found]
    from gateway.session_identity import identity_of  # type: ignore[import-not-found]
    from gateway.session_ingress import viewer_turn  # type: ignore[import-not-found]

    live, event = viewer_turn.get(), _SESSION_TURN_EVENT.get()
    if live is None or event is None or is_delegated_child_context():
        return None
    source = event.source
    if str(getattr(source.platform, "value", source.platform)) not in {"feishu", "lark"}:
        return None
    key = str(get_session_env("HERMES_SESSION_KEY") or "")
    with live.event_stream.lock:
        stamp = live.event_stream.execution
        inbound = str(event.message_id or "")
        if (not inbound or stamp.get("admission_id") != inbound or not stamp.get("execution_generation")
                or not stamp.get("authority_epoch") or (live.route != key and not live.detached)
                or str(live.source.chat_id) != str(source.chat_id)):
            return None
        identity = identity_of(source)
        return {"message_id": inbound, "chat_id": str(source.chat_id), "detached": live.detached,
                "owner_home": identity.authorization_home.resolve() if identity is not None else None,
                "anchor_id": str(source.thread_id) if source.thread_id else None,
                "owner_ids": [str(v) for v in (source.user_id, source.user_id_alt) if v]}


def dispatch(event_kind: str, **payload: Any) -> None:
    from gateway.session_context import get_session_env  # type: ignore[import-not-found]
    from hermes_constants import get_hermes_home  # type: ignore[import-not-found]
    from tools.skill_provenance import get_current_write_origin  # type: ignore[import-not-found]

    raw_platform = payload.get("platform") or get_session_env("HERMES_SESSION_PLATFORM") or ""
    platform = str(getattr(raw_platform, "value", raw_platform))
    if platform not in {"feishu", "lark"}:
        return
    key = str(payload.get("session_key") or get_session_env("HERMES_SESSION_KEY") or "")
    home = get_hermes_home().resolve()
    from .native_adapter import _processing_turn

    viewer = viewer_input()
    binding = None if viewer is not None else _processing_turn.get()
    owner = binding[0] if binding is not None and binding[0] in ACTIVE else None
    if get_current_write_origin() == "background_review":
        if event_kind == "tool_end":
            from .native_context import profile_scope
            from .native_reviews import review_buffer
            from .review_receipts import observe_native_result

            receipt_home = owner.cards._profile_home if owner is not None else home
            with profile_scope(receipt_home):
                observe_native_result(review_buffer(receipt_home), **payload)
            chat = get_session_env("HERMES_SESSION_CHAT_ID") or ""
            for adapter in list(ACTIVE):
                if adapter.cards._profile_home == receipt_home and adapter.card_loop is not None and chat:
                    adapter.card_loop.call_soon_threadsafe(adapter.schedule_reviews, chat)
        return
    from gateway.session_ingress import viewer_turn  # type: ignore[import-not-found]

    if viewer_turn.get() is not None and viewer is None:
        return  # stale claim, detached conversation or inherited child context
    if binding is not None and owner is None:
        # A retired adapter's foreground thread cannot bind a replacement turn.
        # Background receipt capture above deliberately remains independent.
        return
    if viewer is not None and viewer["detached"]:
        event_kind = "viewer_detached"
        payload = {key: payload[key] for key in ("session_id", "turn_id", "platform") if key in payload}
    inbound = viewer["message_id"] if viewer else get_session_env("HERMES_SESSION_MESSAGE_ID") or ""
    payload = {**payload, "_inbound_id": inbound}
    if viewer is not None:
        payload["_viewer_input"] = viewer
    target_home = (viewer.get("owner_home") or home) if viewer else home
    for adapter in list(ACTIVE):
        if (
            not key
            or adapter.stopping
            or (owner is not None and adapter is not owner)
            or (owner is None and adapter.cards._profile_home != target_home)
        ):
            continue
        loop = adapter.card_loop
        if loop is None or loop.is_closed():
            continue
        owned_payload = payload
        target_key = key
        if event_kind == "viewer_detached":
            turn = adapter.bridge.messages.get(inbound)
            if turn is None or not turn.viewer:
                continue
            target_key = turn.session_key
        if event_kind == "stop":
            turn = adapter.bridge.turns.get(key)
            if turn is None:
                continue
            owned_payload = {**payload, "_inbound_id": turn.message_id}
        adapter.bridge.enqueue(event_kind, target_key, owned_payload)

        def schedule(target: Any = adapter) -> None:
            if target.stopping:
                return
            task = asyncio.create_task(target.bridge.drain())
            target.card_tasks.add(task)
            task.add_done_callback(target.card_tasks.discard)
            task.add_done_callback(_report)

        loop.call_soon_threadsafe(schedule)


def _report(task: asyncio.Task[Any]) -> None:
    if not task.cancelled() and (error := task.exception()) is not None:
        _logger.error("Native card observer failed", exc_info=(type(error), error, error.__traceback__))


def observe_start(**payload: Any) -> None:
    dispatch("start", **payload)


def observe_reasoning(**payload: Any) -> None:
    if payload.get("kind") == "reasoning":
        dispatch("reasoning", **payload)


def observe_tool_start(**payload: Any) -> None:
    payload["_native_prefixes"] = tool_prefixes(str(payload.get("tool_name") or ""), payload.get("args") or {})
    dispatch("tool_start", **payload)


def observe_tool_end(**payload: Any) -> None:
    dispatch("tool_end", **payload)


def observe_usage(**payload: Any) -> None:
    from agent.agent_runtime_helpers import extract_reasoning  # type: ignore[import-not-found]
    from agent.message_content import flatten_message_text  # type: ignore[import-not-found]

    message = payload.pop("assistant_message", None)
    payload["_reasoning"] = extract_reasoning(None, message) or ""
    payload["_answer"] = flatten_message_text(getattr(message, "content", "") or "", sep="")
    prefixes: list[str] = []
    for call in getattr(message, "tool_calls", None) or []:
        function = getattr(call, "function", None)
        try:
            args = json.loads(getattr(function, "arguments", "{}") or "{}")
        except ValueError:
            args = {}
        prefixes.extend(tool_prefixes(str(getattr(function, "name", "")), args if isinstance(args, dict) else {}))
    payload["_native_prefixes"] = prefixes
    dispatch("usage", **payload)


def observe_final(**payload: Any) -> None:
    from agent.turn_finalizer import _last_turn_reasoning  # type: ignore[import-not-found]

    answer = payload.get("assistant_response")
    if not isinstance(answer, str):
        return
    reasoning = _last_turn_reasoning(payload.get("conversation_history") or [])
    # Keep only canonical current-turn output and identity. Do not queue the
    # user's input or the full transcript carried by the official hook.
    dispatch("final", **{key: payload[key] for key in ("session_id", "turn_id", "platform", "model") if key in payload},
             _answer=answer, _reasoning=reasoning if isinstance(reasoning, str) else "")


def tool_prefixes(name: str, args: dict[str, Any]) -> list[str]:
    from agent.display import get_tool_emoji, get_tool_verb  # type: ignore[import-not-found]
    from agent.i18n import t  # type: ignore[import-not-found]

    if not name:
        return []
    emoji = get_tool_emoji(name, default="⚙️")
    prefixes = [
        f"{emoji} {name}",
        t("gateway.progress.tool_pending", emoji=emoji, tool=name),
        t("gateway.progress.tool_head", emoji=emoji, tool=name),
    ]
    verb = get_tool_verb(name)
    if verb:
        prefixes.append(f"{emoji} {verb}")
    if name == "terminal" and isinstance(args.get("command"), str):
        # Consecutive terminal progress blocks omit the repeated tool heading.
        prefixes.append("```\n" + args["command"].strip().split("\n", 1)[0][:16])
    return [prefix for prefix in prefixes if prefix.strip()]


def observe_end(**payload: Any) -> None:
    dispatch("end", **payload)


def observe_human_request(**payload: Any) -> None:
    dispatch("human_request", **payload)


def observe_human_resolved(**payload: Any) -> None:
    dispatch("human_resolved", **payload)


def observe_stop(**payload: Any) -> None:
    dispatch("stop", **payload)
