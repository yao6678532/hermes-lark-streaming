"""Card session state shared by controller and card orchestration."""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import Future as ConcurrentFuture
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from .flush import CARDKIT_MS, FlushController
from .preview import InterimPreviewState
from .progress import ProgressState
from .reasoning import MergedReasoningState
from .segments import Segment, SegmentState
from .toolpanel import ToolPanelState
from .tooluse import ToolUseTracker
from .unavailable_guard import UnavailableGuard

if TYPE_CHECKING:
    from .image import ImageResolver


class SessionState(StrEnum):
    IDLE = "idle"
    CREATING = "creating"
    STREAMING = "streaming"
    CLARIFY_PAUSED = "clarify_paused"
    COMPLETED = "completed"
    FAILED = "failed"
    ABORTED = "aborted"

    @property
    def is_terminal(self) -> bool:
        return self in {
            SessionState.COMPLETED,
            SessionState.FAILED,
            SessionState.ABORTED,
        }


class CardSession:
    """单条消息的卡片会话状态."""

    __slots__ = (
        "__weakref__",
        "_loop",
        "agent_status",
        "agent_status_created",
        "anchor_id",
        "card_generation",
        "card_id",
        "card_msg_id",
        "chat_id",
        "clarify_pending_split",
        "create_task",
        "created_at",
        "delivery_uncertain",
        "element_count",
        "first_visible_pending_source",
        "first_visible_rendered_generation",
        "first_visible_urgent_generation",
        "flush",
        "footer",
        "guard",
        "image_resolver",
        "interim_preview",
        "last_activity_at",
        "merged_reasoning",
        "message_id",
        "progress",
        "reply_to_inbound",
        "segment_state",
        "sequence",
        "session_key",
        "split_disabled",
        "split_index",
        "state",
        "tool_panel",
        "tool_use",
    )

    def __init__(
        self,
        message_id: str,
        chat_id: str,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.message_id = message_id
        self.anchor_id: str | None = None
        self.reply_to_inbound = True
        self.delivery_uncertain = False
        self.chat_id = chat_id
        self.session_key: str | None = None
        self.create_task: asyncio.Future[Any] | ConcurrentFuture | None = None
        self.state = SessionState.IDLE
        self.card_msg_id: str | None = None
        self.card_id: str | None = None
        self.card_generation = 0
        self.first_visible_pending_source: str | None = None
        self.first_visible_urgent_generation = -1
        self.first_visible_rendered_generation = -1
        self.tool_use = ToolUseTracker()
        self.tool_panel = ToolPanelState()
        self.flush = FlushController(throttle_ms=CARDKIT_MS, loop=loop)
        self.footer: dict[str, Any] = {}
        self.sequence = 1
        self._loop = loop
        self.created_at = time.time()
        self.last_activity_at = self.created_at
        self.agent_status: str | None = None
        self.agent_status_created = False

        self.guard = UnavailableGuard(
            reply_to_message_id=message_id,
            get_card_message_id=lambda: self.card_msg_id,
            on_terminate=self.mark_failed,
        )

        self.image_resolver: ImageResolver | None = None
        self.segment_state: SegmentState | None = SegmentState()
        self.interim_preview = InterimPreviewState()
        self.merged_reasoning = MergedReasoningState()
        self.progress = ProgressState()
        self.element_count: int = 0
        self.split_disabled = False
        self.split_index: int = 0
        self.clarify_pending_split: bool = False

    @property
    def has_card(self) -> bool:
        return bool(self.card_id or self.card_msg_id)

    def set_card(
        self,
        *,
        card_id: str,
        card_msg_id: str,
        preserve_pending_visible: bool = False,
    ) -> None:
        """Assign a new physical card and advance its flush ownership token."""
        if self.card_id != card_id:
            self.card_generation += 1
            if not preserve_pending_visible:
                self.first_visible_pending_source = None
        self.card_id = card_id
        self.card_msg_id = card_msg_id

    def mark_failed(self) -> None:
        self.progress.clear()
        self.interim_preview.start_final()
        self.state = SessionState.FAILED

    def active_segments(self) -> list[Segment]:
        if self.segment_state is None:
            return []
        return self.segment_state.segments[self.split_index:]
