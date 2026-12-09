"""Native Feishu adapter; reuse the local CardKit design and controller."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from gateway.platforms.base import SendResult  # type: ignore[import-not-found]
from gateway.session_context import get_session_env  # type: ignore[import-not-found]

from .card_mutations import MUTATION_SCOPE, SHUTDOWN_WRITES
from .cardkit.builder import build_background_card, build_cron_card
from .cardkit.interaction_builder import (
    COMMAND_SELECT_ACTION,
    CommandCardStatus,
    build_approval_card,
    restyle_command_card,
)
from .config import Config
from .controller import get_controller
from .feishu import DeliveryUncertain, FeishuClient, FeishuClientConfig
from .interactions.clarify import ClarifyAdapterProxy
from .native_bridge import NativeBridge, NativeTurn
from .native_context import native_home, profile_scope
from .native_history import DeliveryHistory
from .native_hooks import ACTIVE
from .native_reviews import NativeReviews
from .patch import on_feishu_interaction_action, on_feishu_normalize

_logger = logging.getLogger(__name__)
SHUTDOWN_BUDGET_SEC = 5.0
CHOICE_RESULT_TIMEOUT_SEC = 8.0
_approval_prompt: ContextVar[Any] = ContextVar("hls_approval_prompt", default=None)
_processing_turn: ContextVar[tuple[Any, NativeTurn] | None] = ContextVar("hls_processing_turn", default=None)


if TYPE_CHECKING:
    from plugins.platforms.feishu.adapter import FeishuAdapter as _FeishuBase  # type: ignore[import-not-found]
else:
    _FeishuBase = object


def make_streaming_adapter(builtin: Any) -> type[Any]:
    class FeishuStreamingAdapter(_StreamingAdapter, builtin.FeishuAdapter):
        _feishu = builtin

    return FeishuStreamingAdapter


class _StreamingAdapter(_FeishuBase):  # type: ignore[misc, valid-type]
    """Official edit transport avoids native frames mixing prose and tool overlays."""

    _feishu: Any

    SUPPORTS_MESSAGE_EDITING = True
    SUPPORTS_NATIVE_STREAMING = False
    REQUIRES_EDIT_FINALIZE = True

    def __init__(self, config: Any) -> None:
        super().__init__(config)
        self.cards = get_controller()
        self._mutation_registry = self.cards._card_mutations
        self._mutation_epoch = self._mutation_registry.rearm()
        self._profile_home = self.cards._profile_home
        # Use the credentials already resolved by the built-in adapter. This also
        # covers platform.extra credentials without changing Config precedence.
        self.cards._client = FeishuClient(
            FeishuClientConfig(
                app_id=self._app_id,
                app_secret=self._app_secret,
                base_url="https://open.larksuite.com" if self._domain_name == "lark" else "https://open.feishu.cn",
            ),
            mutations=self.cards._card_mutations,
        )
        self.cards._initialized = True
        self.cards._transport_configured = bool(self._app_id and self._app_secret)
        self.stopping = False
        self.history = DeliveryHistory()
        self.bridge = NativeBridge(self.cards)
        self.bridge.answer_projector = self._card_answer_text
        self.bridge.finished = self.history
        self.bridge.on_completed = self._forget_turn
        self.bridge.on_viewer_terminal = self._complete_turn
        self.cards._native_owned = lambda session: (
            (turn := self.bridge.messages.get(session.message_id)) is not None and not turn.completed
        )
        self.card_loop: asyncio.AbstractEventLoop | None = None
        self.card_tasks: set[asyncio.Task[Any]] = set()
        self._card_messages: dict[str, NativeTurn] = {}
        self._card_streams: dict[str, str] = {}
        self.reviews = NativeReviews(self.cards)
        self._review_tasks: dict[str, asyncio.Task[Any]] = {}
        self._hermes_lark_interaction_controller = self.cards
        ACTIVE.add(self)

    def _forget_turn(self, turn: NativeTurn) -> None:
        for ident, owner in list(self._card_messages.items()):
            if owner is turn:
                self.history.add(ident, turn.chat_id, "card")
                self._card_messages.pop(ident, None)
                self._card_streams.pop(ident, None)
        self.history.add(turn.card_message_id, turn.chat_id, "card")

    async def _native_send(
        self,
        chat_id: str,
        content: str,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        if self.stopping:
            return SendResult(success=False, error="Adapter is shutting down")
        result = await super().send(chat_id, content, reply_to=reply_to, metadata=metadata)
        if result.success:
            self.history.add(result.message_id, chat_id, "native")
        return result

    @native_home
    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if self.stopping:
            self._mutation_epoch = self._mutation_registry.rearm()
            self.bridge._mutation_epoch = self.reviews._mutation_epoch = self._mutation_epoch
            self.stopping = self.bridge.stopping = False
            self._review_tasks.clear()
            assert self.cards._client is not None
            self.cards._client = FeishuClient(self.cards._client.config, mutations=self._mutation_registry)
        MUTATION_SCOPE.set((id(self._mutation_registry), self._mutation_epoch))
        connected = await super().connect(is_reconnect=is_reconnect)
        from .native_runtime import record_adapter

        record_adapter(self.cards._profile_home, connected=bool(connected), adapter=type(self).__name__)
        if connected:
            ACTIVE.add(self)
            self.card_loop = asyncio.get_running_loop()
            self.cards._loop = self.card_loop
            for chat in self.reviews.buffer.pending_chats(self.cards._profile_home):
                self.schedule_reviews(chat)
            _logger.info("Hermes Lark native adapter connected: profile=%s", self.cards._profile_home.name)
        return bool(connected)

    @native_home
    async def handle_message(self, event: Any) -> None:
        self.card_loop = asyncio.get_running_loop()
        on_feishu_normalize(message_id=event.message_id, event=event, source=event.source)
        key = self._event_session_key(event)
        if await on_feishu_interaction_action(
            message_id=event.message_id,
            source=event.source,
            event=event,
            session_key=key,
        ):
            return
        await super().handle_message(event)

    @native_home
    async def on_processing_start(self, event: Any) -> None:
        self.card_loop = asyncio.get_running_loop()
        self.cards._loop = self.card_loop
        await self.bridge.drain()
        key = self._event_session_key(event)
        previous = self.bridge.route(key)
        if previous is not None:
            if not previous.terminal:
                previous.interrupted = True
            await self._complete_turn(previous)
        turn = self.bridge.admit(event, key)
        _processing_turn.set((self, turn))
        await super().on_processing_start(event)

    @native_home
    async def on_processing_complete(self, event: Any, outcome: Any) -> None:
        try:
            await self.bridge.drain()
            turn = self.bridge.messages.get(str(event.message_id or ""))
            if turn is not None and not turn.completed:
                turn.terminal = True
                async with self.bridge.lock:
                    delivered = await self._complete_turn(turn)
                if not delivered and not turn.interrupted:
                    from gateway.platforms.event import ProcessingOutcome  # type: ignore[import-not-found]

                    outcome = ProcessingOutcome.FAILURE
            if turn is not None:
                self.schedule_reviews(turn.chat_id)
        finally:
            await super().on_processing_complete(event, outcome)

    async def _complete_turn(self, turn: NativeTurn) -> bool:
        if turn.completed:
            return not turn.fallback or turn.native_fallback_sent
        delivered = await self.bridge.complete(turn) or turn.native_fallback_sent
        if (
            not delivered
            and turn.answer
            and not turn.interrupted
            and not turn.native_fallback_sent
            and not turn.delivery_uncertain
        ):
            result = await self._native_send(
                turn.chat_id,
                turn.answer,
                reply_to=turn.anchor_id,
                metadata={"notify": True},
            )
            turn.native_fallback_sent = bool(result.success)
            if turn.viewer and result.success:
                turn.card_message_id = result.message_id or turn.card_message_id
            delivered = turn.native_fallback_sent
        if delivered or turn.interrupted:
            turn.answer = ""
        if turn.viewer:
            self.history.add(turn.message_id, turn.chat_id, "viewer", outbound_id=turn.card_message_id,
                             delivered=bool(delivered))
        return bool(delivered)

    @native_home
    async def send_final_ledgered(
        self, event: Any, session_key: str, text_content: str, metadata: dict[str, Any], *,
        reply_to: str | None, is_ephemeral_response: bool = False,
    ) -> Any:
        # App continuations settle outside the adapter's inbound lifecycle AND
        # outside the execution's ContextVars. Bind the exact admission for the
        # inherited ledger/send/retry path; never look up the latest chat card.
        live = self._final_delivery_adapter(event.source)
        if live is not self:
            return await live.send_final_ledgered(event, session_key, text_content, metadata,
                                                 reply_to=reply_to, is_ephemeral_response=is_ephemeral_response)
        await self.bridge.drain()
        inbound = str(event.message_id or "")
        turn = self.bridge.messages.get(inbound)
        record = self.history.get(inbound)
        if (turn is None and record is not None and record.kind == "viewer"
                and record.chat_id == str(event.source.chat_id)):
            turn = NativeTurn(inbound, session_key, record.chat_id, None, frozenset(), viewer=True,
                              completed=True, terminal=True, fallback=not record.delivered,
                              card_message_id=record.outbound_id or "")
        if (turn is None and record is None and inbound and self.cards.enabled and not is_ephemeral_response
                and not getattr(event, "internal", False) and self.bridge.route(session_key) is None):
            # A final-only command/recovered turn may produce no agent hooks.
            turn = self.bridge.admit(event, session_key)
            turn.viewer = True
            turn.anchor_id = getattr(event.source, "thread_id", None) or None
        if turn is not None and (turn.session_key != session_key or turn.chat_id != str(event.source.chat_id)):
            turn = None
        token = _processing_turn.set((self, turn)) if turn is not None else None
        try:
            return await super().send_final_ledgered(event, session_key, text_content, metadata,
                                                     reply_to=reply_to, is_ephemeral_response=is_ephemeral_response)
        finally:
            if token is not None:
                _processing_turn.reset(token)

    def _turn(self, chat_id: str) -> NativeTurn | None:
        bound = _processing_turn.get()
        if bound is not None and bound[0] is self and bound[1].chat_id == chat_id:
            return bound[1]
        key = str(get_session_env("HERMES_SESSION_KEY") or "")
        turn = self.bridge.route(key)
        if turn is not None and turn.chat_id == chat_id:
            return turn
        from .native_hooks import viewer_input

        viewer = viewer_input()
        if viewer is not None and not viewer["detached"] and viewer["chat_id"] == chat_id:
            record = self.history.get(viewer["message_id"])
            if record is not None and record.kind == "viewer" and record.chat_id == chat_id:
                return NativeTurn(viewer["message_id"], key, chat_id, None, frozenset(), viewer=True,
                                  completed=True, terminal=True, fallback=not record.delivered,
                                  card_message_id=record.outbound_id or "")
        return None

    def _without_cursor(self, content: str, finalize: bool) -> str:
        from gateway.config import StreamingConfig  # type: ignore[import-not-found]

        cursor = StreamingConfig.from_dict(self.cards._cfg._reload().get("streaming", {})).cursor
        return content.removesuffix(cursor) if cursor and not finalize else content

    def _card_answer_text(self, turn: NativeTurn, iteration: int, text: str) -> str:
        if turn.final_answer is not None and iteration == turn.answer_iteration:
            reasoning = turn.final_reasoning or ""
            expected = turn.final_answer
        else:
            # The host walks back to the latest non-empty reasoning of THIS
            # turn; a tool-only step can own it while the final API has none.
            owner = max((key for key, value in turn.expected_reasoning.items()
                         if key <= iteration and value), default=0)
            reasoning = turn.expected_reasoning.get(owner, "")
            expected = turn.expected_answers.get(iteration, "")
        session = self.cards._sessions.get(turn.message_id)
        if (not reasoning or not reasoning.strip() or not expected or text.startswith(expected)
                or not self.cards._cfg.show_reasoning
                or session is None
                or session.segment_state is None or not any(
                    s.type.value == "reasoning" and reasoning in s.text for s in session.segment_state.segments
                )):
            return text
        # Reuse the host's read-only projection, including locale, quote style,
        # fence escaping and 15-line elision. Never strip a header by regex.
        try:
            from gateway.config import Platform  # type: ignore[import-not-found]
            from gateway.run_turn_persistence import GatewayTurnPersistenceMixin  # type: ignore[import-not-found]
            from gateway.session import SessionSource  # type: ignore[import-not-found]

            marker = "\u2063__HLS_REASONING_BODY__\u2063"
            renderer = GatewayTurnPersistenceMixin()
            renderer._show_reasoning = True
            rendered = renderer._hmwa_prepend_reasoning(
                {"last_reasoning": reasoning}, marker,
                SessionSource(platform=Platform("feishu"), chat_id=turn.chat_id), False,
            )
            if not rendered.endswith(marker):
                return text
            prefix = rendered[:-len(marker)]
        except Exception as error:
            _logger.warning("Native reasoning projection unavailable; keeping body (error_type=%s)",
                            type(error).__name__)
            return text
        if prefix and text.startswith(prefix) and len(text) > len(prefix):
            _logger.debug("Removed duplicate native reasoning projection: iteration=%d", iteration)
            return text[len(prefix):]
        return text

    def prefers_fresh_final_streaming(self, _content: str) -> bool:
        return False

    def max_message_length_for_chat(self, chat_id: str) -> int:
        turn = self._turn(chat_id)
        if self.cards.enabled and turn is not None and not turn.fallback and not turn.completed:
            # The controller owns CardKit rollover. A host plaintext split
            # would replace one cumulative answer with its final 8k tail.
            return 1_000_000_000
        return int(super().max_message_length_for_chat(chat_id))

    @native_home
    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        if self.stopping:
            return SendResult(success=False, error="Adapter is shutting down")
        md = metadata or {}
        await self.bridge.drain()
        turn = self._turn(chat_id)
        if turn is not None and turn.viewer:
            reply_to = turn.anchor_id
            if turn.delivery_uncertain:
                return SendResult(success=False, error="Card delivery acknowledgement timeout")
        from agent.i18n import t  # type: ignore[import-not-found]

        if self.cards.enabled and md.get("job_id"):
            try:
                assert self.cards._client is not None
                ident = await self.cards._client.send_card_to_chat(
                    chat_id,
                    build_cron_card(content),
                    reply_to_message_id=reply_to or md.get("thread_id"),
                )
                return SendResult(success=True, message_id=ident)
            except DeliveryUncertain as error:
                return SendResult(success=False, error=str(error))
            except Exception:
                _logger.warning("Cron card failed; using native delivery", exc_info=True)
                return await self._native_send(chat_id, content, reply_to=reply_to, metadata=metadata)
        background_template = t("gateway.background.complete_header", preview="{preview}")
        background_prefix, _, background_suffix = background_template.partition("{preview}")
        if self.cards.enabled and background_suffix and content.startswith(background_prefix):
            preview, found, body = content[len(background_prefix) :].partition(background_suffix)
            if found:
                try:
                    assert self.cards._client is not None
                    ident = await self.cards._client.send_card_to_chat(
                        chat_id,
                        build_background_card(preview, body),
                        reply_to_message_id=reply_to or md.get("thread_id"),
                    )
                    return SendResult(success=True, message_id=ident)
                except DeliveryUncertain as error:
                    return SendResult(success=False, error=str(error))
                except Exception:
                    _logger.warning("Background card failed; using native delivery", exc_info=True)
                    return await self._native_send(chat_id, content, reply_to=reply_to, metadata=metadata)
        if self.cards.enabled and md.get("_interim_send"):
            from .agent_status import AgentStatusEvent, conversation_key

            if content.startswith(t("display.review.summary_callback", summary="")):
                # The native notification remains a fallback if its observer failed.
                await self.reviews.deliver(chat_id)
                ref = self.cards._agent_status_manager.registry.get(conversation_key(chat_id))
                if not self.reviews.covers(chat_id, content) and (ref is None or ref.agent_status != content):
                    await self.cards._deliver_agent_status(
                        event=AgentStatusEvent.background_review(
                            conversation_key=conversation_key(chat_id),
                            text=content,
                        ),
                        chat_id=chat_id,
                    )
                return SendResult(success=True, message_id=ref.message_id if ref else None)
            if turn is not None and not turn.completed:
                heartbeat = re.escape(t("gateway.progress.working_heartbeat", minutes="{minutes}", detail="{detail}"))
                heartbeat = heartbeat.replace(re.escape("{minutes}"), r"(?P<minutes>\d+)")
                heartbeat = heartbeat.replace(re.escape("{detail}"), r".*")
                match = re.fullmatch(heartbeat, content, flags=re.DOTALL)
                elapsed = float(match.group("minutes")) * 60 if match and "minutes" in match.groupdict() else None
                if elapsed is None:
                    from gateway.display_config import resolve_display_setting  # type: ignore[import-not-found]
                    from gateway.status_phrases import resolve_status_phrase_catalog  # type: ignore[import-not-found]

                    config = self.cards._cfg._reload()
                    mode = resolve_display_setting(config, "feishu", "long_running_notifications", True)
                    catalog = resolve_status_phrase_catalog(config, "feishu")
                    if str(mode).lower() == "generic" and content in catalog["status"]:
                        elapsed = float(int((time.monotonic() - turn.started_at) // 60) * 60)
                if elapsed is not None:
                    from gateway.run import _current_max_iterations  # type: ignore[import-not-found]

                    if self.cards.on_long_running_progress(
                        message_id=turn.message_id,
                        elapsed_seconds=elapsed,
                        iteration=turn.iteration,
                        max_iterations=_current_max_iterations(),
                    ):
                        return SendResult(success=True)
                    return await self._native_send(chat_id, content, reply_to=reply_to, metadata=metadata)
        if turn is not None and turn.completed and (md.get("expect_edits") or md.get("notify")):
            delivered = not turn.fallback or turn.native_fallback_sent
            return SendResult(success=delivered if turn.viewer else True, message_id=turn.card_message_id,
                              error=None if delivered else "Card final delivery was not confirmed")
        if self.cards.enabled and turn is not None and not turn.fallback and not turn.completed:
            if md.get("_interim_send") and not md.get("non_conversational"):
                if await self.bridge.ensure_card(turn):
                    available = [
                        key
                        for key, text in turn.expected_answers.items()
                        if text.strip() and key not in turn.stream_iterations.values()
                    ]
                    turn.stream_iterations["preview:" + uuid.uuid4().hex] = min(available, default=turn.iteration)
                    if self.cards.on_thinking(
                        message_id=turn.message_id,
                        text=content,
                        api_mode=turn.api_mode,
                        source="interim_commentary",
                    ):
                        return SendResult(success=True, message_id=turn.card_message_id)
                    return await self._native_send(chat_id, content, reply_to=reply_to, metadata=metadata)
            elif md.get("expect_edits") or md.get("notify"):
                final = bool(md.get("notify")) and not md.get("expect_edits")
                stream_id = uuid.uuid4().hex
                if await self.bridge.frame(
                    turn,
                    self._without_cursor(content, final),
                    stream_id=stream_id,
                    finalize=final,
                ):
                    self._card_messages[turn.card_message_id] = turn
                    self._card_streams[turn.card_message_id] = stream_id
                    if turn.viewer and final:
                        turn.terminal = True
                        delivered = await self._complete_turn(turn)
                        return SendResult(success=delivered, message_id=turn.card_message_id,
                                          error=None if delivered else "Card final delivery was not confirmed")
                    return SendResult(success=True, message_id=turn.card_message_id)
                turn.fallback = True
                if turn.viewer and turn.delivery_uncertain:
                    await self._complete_turn(turn)
                    return SendResult(success=False, error="Card delivery acknowledgement timeout")
            elif turn.turn_id and any(content.startswith(prefix) for prefix in turn.native_tool_prefixes):
                # Gateway tool chrome is represented by the official tool hooks.
                return SendResult(success=True, message_id=None)
        result = await self._native_send(chat_id, content, reply_to=reply_to, metadata=metadata)
        if turn is not None and turn.fallback and md.get("notify"):
            turn.native_fallback_sent = bool(result.success)
            if turn.viewer:
                await self.bridge.complete(turn)
                self.history.add(turn.message_id, turn.chat_id, "viewer", outbound_id=result.message_id,
                                 delivered=bool(result.success))
        return result

    @native_home
    async def send_or_update_status(
        self,
        chat_id: str,
        status_key: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        # Native status is independent from tool chrome and model commentary.
        return await self._native_send(chat_id, content, metadata=metadata)

    @native_home
    async def edit_message(
        self,
        chat_id: str,
        message_id: str,
        content: str,
        *,
        finalize: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        if self.stopping:
            return SendResult(success=False, error="Adapter is shutting down")
        turn = self._card_messages.get(message_id)
        if turn is None:
            previous = self.history.get(message_id)
            if previous is None or previous.chat_id != chat_id:
                return SendResult(success=False, error="Unknown message ownership")
            if previous.kind == "card":
                return SendResult(success=True, message_id=message_id)
            if previous.kind == "native":
                return await super().edit_message(chat_id, message_id, content, finalize=finalize)
            return SendResult(success=False, error="Message is not an owned outbound delivery")
        if turn.completed:
            return SendResult(success=True, message_id=message_id)
        if turn.chat_id != chat_id or turn.fallback:
            return SendResult(success=False, error="Card stream is no longer active")
        if await self.bridge.frame(
            turn,
            self._without_cursor(content, finalize),
            stream_id=self._card_streams[message_id],
            finalize=finalize,
        ):
            if turn.viewer and finalize and turn.terminal:
                delivered = await self._complete_turn(turn)
                return SendResult(success=delivered, message_id=message_id,
                                  error=None if delivered else "Card final delivery was not confirmed")
            return SendResult(success=True, message_id=message_id)
        if turn.viewer and turn.completed:
            # An end observer can complete the card while frame() drains its
            # queue. A late stream finalize must ACK that delivery, not cause
            # the host consumer to resend it as native text.
            delivered = not turn.fallback or turn.native_fallback_sent
            return SendResult(success=delivered, message_id=message_id,
                              error=None if delivered else "Card final delivery was not confirmed")
        return SendResult(success=False, error="CardKit delivery failed")

    @native_home
    async def send_clarify(
        self,
        chat_id: str,
        question: str,
        choices: list[str] | None,
        clarify_id: str,
        session_key: str,
        metadata: dict[str, Any] | None = None,
        multi_select: bool = False,
    ) -> Any:
        turn = self.bridge.route(session_key)
        owner_ids = turn.owner_ids if turn else frozenset()
        # The proxy annotates its wrapped adapter; a super object is read-only.
        # Supply only the native fallback method so the proxy cannot recurse.
        from types import SimpleNamespace

        proxy = ClarifyAdapterProxy(
            SimpleNamespace(send_clarify=super().send_clarify),
            self.cards,
            owner_ids,
        )
        return await proxy.send_clarify(
            chat_id,
            question,
            choices,
            clarify_id,
            session_key,
            metadata=metadata,
            multi_select=multi_select,
        )

    @native_home
    async def interrupt_session_activity(
        self,
        session_key: str,
        chat_id: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        try:
            await self.bridge.drain()
            turn = self.bridge.route(session_key)
            if turn is not None:
                turn.interrupted = turn.terminal = True
                async with self.bridge.lock:
                    await self.bridge.complete(turn)
        finally:
            await super().interrupt_session_activity(session_key, chat_id, metadata)

    def schedule_reviews(self, chat_id: str) -> None:
        if self.stopping:
            return
        if chat_id in self._review_tasks:
            return

        async def deliver() -> None:
            try:
                for delay in (0.25, 1, 3, 10):
                    await asyncio.sleep(delay)
                    delivered = await self.reviews.deliver(chat_id)
                    if delivered and not self.reviews.buffer.snapshot(self.cards._profile_home, chat_id).receipts:
                        break
            finally:
                if self._review_tasks.get(chat_id) is asyncio.current_task():
                    self._review_tasks.pop(chat_id, None)

        task = asyncio.create_task(deliver())
        self._review_tasks[chat_id] = task
        self.card_tasks.add(task)
        task.add_done_callback(self.card_tasks.discard)
        task.add_done_callback(self.cards._on_bg_task_done)

    def _command_card_style(
        self, card: dict[str, Any], status: CommandCardStatus, *, compact_choices: bool = False,
    ) -> dict[str, Any]:
        # SDK callback threads need the owning profile, just like async sends.
        with profile_scope(self._profile_home):
            if not self.cards.enabled:
                return card
            return restyle_command_card(card, status=status, compact_choices=compact_choices)

    def _picker_card(
        self, header: str, template: str, body: str, *, actions: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        card = super()._picker_card(header, template, body, actions=actions)
        return self._command_card_style(card, "pending" if actions else "selected", compact_choices=True)

    def _handle_choice_picker_card_action(self, *, event: Any, action_value: dict[str, Any], loop: Any) -> Any:
        if self.stopping:
            return self._card_response()
        if action_value.get("hermes_choice_picker_action") == COMMAND_SELECT_ACTION:
            action = getattr(event, "action", None)
            option = getattr(action, "option", None)
            # A standalone select emits action.option, not a button's fixed
            # index. Translate only that wire difference; the host still owns
            # authorization, state claiming, bounds checks and application.
            if (getattr(action, "tag", None) != "select_static"
                    or type(action_value.get("picker_id")) is not int
                    or not isinstance(option, str) or re.fullmatch(r"0|[1-9][0-9]{0,2}", option) is None):
                return self._card_response()
            action_value = {**action_value, "hermes_choice_picker_action": option}
        ident = action_value.get("picker_id")
        state = self._choice_picker_state.get(ident) if type(ident) is int else None
        with profile_scope(self._profile_home):
            inline_result = self.cards.enabled and bool(state and state.get("message_id"))
        response = super()._handle_choice_picker_card_action(event=event, action_value=action_value, loop=loop)
        if inline_result and getattr(response, "card", None) is not None:
            # Do not race an old snapshot in the synchronous ACK against the
            # authoritative async result PATCH. A slow ACK must not restore it.
            return self._card_response()
        return response

    @native_home
    async def _apply_choice_picker_selection(self, state: dict[str, Any], value: str) -> None:
        if not self.cards.enabled or not state.get("message_id"):
            await super()._apply_choice_picker_selection(state, value)
            return
        if self.stopping:
            return
        epoch = self._mutation_epoch
        failed = False
        try:
            result = await state["on_choice_selected"](state["chat_id"], value)
        except Exception as error:
            _logger.warning("Native choice application failed", exc_info=True)
            result = self._feishu.t("platform.feishu.picker.apply_error", error=str(error))
            failed = True
        # The title/body snapshot can describe an old scope, strength or mode.
        # Use only the real applier's response, including next-message timing.
        label = next((str(c.get("label") or value) for c in state["choices"]
                      if str(c.get("value") or "") == value), value)
        text = str(result) if result else f"✓ **{label}**"
        if self.stopping or epoch != self._mutation_epoch:
            return
        card = super()._picker_card(state["header"], "red" if failed else "blue", text)
        card = restyle_command_card(card, status="failed" if failed else "processed")
        client = self._client

        def patch_if_current(request: Any) -> Any:
            if self.stopping or epoch != self._mutation_epoch or self._client is not client or client is None:
                return None
            return client.im.v1.message.patch(request)

        try:
            body = self._feishu._sdk_build(
                self._feishu.PatchMessageRequestBody, content=json.dumps(card, ensure_ascii=False),
            )
            request = self._feishu._sdk_build(
                self._feishu.PatchMessageRequest, message_id=state["message_id"], request_body=body,
            )
            async with asyncio.timeout(CHOICE_RESULT_TIMEOUT_SEC):
                response = await self._run_blocking(patch_if_current, request)
            if self._response_succeeded(response):
                return
            _logger.warning("Choice result card update rejected; using confirmation fallback")
        except Exception:
            _logger.warning("Choice result card update failed; using confirmation fallback", exc_info=True)
        # Never re-apply the choice to retry presentation. A failed card update
        # retains one native confirmation instead of swallowing the result.
        if not self.stopping and epoch == self._mutation_epoch:
            await self.send(state["chat_id"], text, metadata=state.get("metadata"))

    def _build_update_prompt_card(self, *, prompt: str, default: str, prompt_id: int) -> dict[str, Any]:
        card = super()._build_update_prompt_card(prompt=prompt, default=default, prompt_id=prompt_id)
        return self._command_card_style(card, "pending")

    def _build_resolved_update_prompt_card(self, *, answer: str, user_name: str) -> dict[str, Any]:
        card = super()._build_resolved_update_prompt_card(answer=answer, user_name=user_name)
        return self._command_card_style(card, "confirmed" if answer == "y" else "cancelled")

    async def _send_exec_approval_prompt(self, prompt: Any) -> SendResult:
        token = _approval_prompt.set(prompt)
        try:
            return await super()._send_exec_approval_prompt(prompt)
        finally:
            _approval_prompt.reset(token)

    async def _send_interactive_card(self, chat_id: str, card: dict[str, Any], *args: Any, **kwargs: Any) -> SendResult:
        if self.stopping:
            return SendResult(success=False, error="Adapter is shutting down")
        prompt = _approval_prompt.get()
        if prompt is not None and self.cards.approval_card_enabled:
            from .interactions.approval import transform_approval_card

            card = transform_approval_card(
                registry=self.cards.approval_registry,
                adapter=self,
                card=card,
                chat_id=chat_id,
                command=prompt.command,
                session_key=prompt.session_key,
                description=prompt.description,
            )
        return await super()._send_interactive_card(chat_id, card, *args, **kwargs)

    @staticmethod
    def _build_resolved_approval_card(*, choice: str, user_name: str, body: str | None = None) -> dict[str, Any]:
        return build_approval_card(
            command=body or "",
            description="",
            buttons=[],
            status="denied" if choice == "deny" else "approved",
            decision=choice,
        )

    def _handle_approval_card_action(self, *, event: Any, action_value: dict[str, Any], loop: Any) -> Any:
        approval_id = action_value.get("approval_id")
        owned = self.cards.approval_registry.get(id(self), approval_id)
        if owned is None:
            return super()._handle_approval_card_action(event=event, action_value=action_value, loop=loop)
        state = self._approval_state.get(approval_id)
        if not state:
            return self._card_response()
        validate = getattr(self._feishu, "validate_card_action", None)
        if validate is None:
            checked = self._validate_card_action(event=event, state=state, label="approval", ident=approval_id)
        else:
            checked = validate(self, event=event, state=state, label="approval", ident=approval_id)
        if checked is None:
            return self._card_response()
        open_id, chat_id, _name, user_id, _union_id = checked
        from gateway.approval_actor import approval_refusal, refusal_text  # type: ignore[import-not-found]

        refusal = approval_refusal(
            state["session_key"],
            user_id or open_id,
            extra=self.config.extra,
            request_id=state.get("request_id"),
        )
        if refusal:
            return self._card_toast(refusal_text(refusal))
        from .interactions.approval import handle_approval_action

        choice = self._feishu._APPROVAL_CHOICE_MAP.get(action_value.get("hermes_action"), "deny")
        result = handle_approval_action(
            registry=self.cards.approval_registry,
            adapter=self,
            approval_id=approval_id,
            action_value=action_value,
            choice=choice,
            open_id=open_id,
            callback_chat_id=chat_id,
            operator_authorized=True,
            request_actor=user_id or open_id,
        )
        return self._card_response(result.card if result else None)

    @native_home
    async def disconnect(self) -> None:
        epoch = self._mutation_epoch
        try:
            await self._shutdown_cards()
        finally:
            ACTIVE.discard(self)
            try:
                from .native_runtime import record_adapter

                if epoch == self._mutation_registry.epoch:
                    record_adapter(self.cards._profile_home, connected=False, adapter=type(self).__name__)
            except Exception:
                _logger.warning("Could not record adapter shutdown", exc_info=True)
            finally:
                await super().disconnect()

    async def _shutdown_cards(self) -> None:
        epoch = self._mutation_registry.epoch
        self.stopping = self.bridge.stopping = True
        ACTIVE.discard(self)
        self.cards._card_mutations.stopping = True
        self.cards._card_mutations.shutdown_deadline = time.monotonic() + SHUTDOWN_BUDGET_SEC
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SHUTDOWN_BUDGET_SEC
        for task in list(self.card_tasks):
            task.cancel()
        self.bridge._queue.clear()
        sessions = {id(s): s for s in self.cards._sessions.values()}
        for session in sessions.values():
            session.flush.mark_completed()
            if session.create_task is not None and not session.create_task.done():
                session.create_task.cancel()
            if session.image_resolver:
                session.image_resolver.cancel_pending()

        async def seal(turn: NativeTurn) -> None:
            token = SHUTDOWN_WRITES.set(True)
            try:
                turn.interrupted = True
                await self.bridge.complete(turn)
            except Exception:
                _logger.warning("Card shutdown seal failed", exc_info=True)
            finally:
                SHUTDOWN_WRITES.reset(token)

        tasks = [asyncio.create_task(seal(turn)) for turn in list(self.bridge.turns.values()) if not turn.completed]
        try:
            if tasks:
                _done, pending = await asyncio.wait(tasks, timeout=max(0.0, deadline - loop.time()))
                for task in pending:
                    task.cancel()
                    task.add_done_callback(self.cards._on_bg_task_done)
                if pending:
                    _logger.warning("Card shutdown budget exhausted: pending=%d", len(pending))
        finally:
            for session in sessions.values():
                self.cards._cleanup_session(session)
            self.bridge.turns.clear()
            self.bridge.messages.clear()
            self._card_messages.clear()
            self._card_streams.clear()
            if epoch == self._mutation_registry.epoch:
                self._mutation_registry.seal_documents()


async def standalone_send(
    builtin: Any,
    config: Any,
    chat_id: str,
    content: str,
    *,
    thread_id: str | None = None,
    media_files: Any = None,
    force_document: bool = False,
) -> dict[str, Any]:
    """Use the same built-in credential resolution without opening a WebSocket."""
    if not Config().enabled:
        return dict(
            await builtin._standalone_send(
                config,
                chat_id,
                content,
                thread_id=thread_id,
                media_files=media_files,
                force_document=force_document,
            )
        )
    adapter = builtin.FeishuAdapter(config)
    client = FeishuClient(
        FeishuClientConfig(
            app_id=adapter._app_id,
            app_secret=adapter._app_secret,
            base_url="https://open.larksuite.com" if adapter._domain_name == "lark" else "https://open.feishu.cn",
        )
    )
    if content.strip():
        try:
            ident = await client.send_card_to_chat(
                chat_id,
                build_cron_card(content),
                reply_to_message_id=thread_id,
            )
        except DeliveryUncertain as error:
            return {"success": False, "platform": "feishu", "chat_id": chat_id, "error": str(error)}
        except Exception:
            return dict(
                await builtin._standalone_send(
                    config,
                    chat_id,
                    content,
                    thread_id=thread_id,
                    media_files=media_files,
                    force_document=force_document,
                )
            )
        if not media_files:
            return {"success": True, "platform": "feishu", "chat_id": chat_id, "message_id": ident}
    # Media delivery reuses the built-in path without re-sending the card's text.
    return dict(
        await builtin._standalone_send(
            config,
            chat_id,
            "",
            thread_id=thread_id,
            media_files=media_files,
            force_document=force_document,
        )
    )
