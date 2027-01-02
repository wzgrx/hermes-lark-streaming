"""Mutable per-message state. Plain data plus a few derived views; no I/O."""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from ..card.model import Block, BlockKind, Footer, Phase, Section, StepStatus, TodoItem, TurnView
from ..transport.channel import CardChannel
from ..transport.flush import Flusher
from ..transport.guard import UnavailableGuard
from ..transport.images import ImageResolver
from ..transport.ledger import DeliveryStatus
from ..transport.media import strip_media_directives
from ..transport.reply_route import ReplyRoute, is_thread_id, normalize_reply_route
from .agents import AgentBook
from .tools import ToolTracker

if TYPE_CHECKING:
    from concurrent.futures import Future as ConcurrentFuture

    from ..transport.client import CardKitClient


class State(StrEnum):
    IDLE = "idle"
    CREATING = "creating"
    STREAMING = "streaming"
    PAUSED = "paused"  # clarify/approval prompt owns the conversation; body updates wait
    COMPLETED = "completed"
    FAILED = "failed"
    ABORTED = "aborted"

    @property
    def terminal(self) -> bool:
        return self in {State.COMPLETED, State.FAILED, State.ABORTED}


@dataclass(eq=False)
class Entry:
    """A mutable timeline block; ``Session.view`` freezes it into a ``card.model.Block``."""

    kind: BlockKind
    key: str
    text: str = ""
    tool_ids: list[int] = field(default_factory=list)
    started: float = field(default_factory=time.monotonic)
    ended: float | None = None
    label: str = ""  # NOTE blocks only
    notice: bool = False  # NOTE blocks only: a Hermes notice folded into the card
    batch: str = ""  # AGENTS blocks only: the delegate_task batch shown in this panel
    answer_index: int | None = None  # ANSWER blocks only: stable across notices and card splits


@dataclass(eq=False)
class Session:
    message_id: str
    chat_id: str
    loop: asyncio.AbstractEventLoop
    anchor_id: str | None = None
    session_key: str | None = None
    state: State = State.IDLE
    created_at: float = field(default_factory=time.time)
    started: float = field(default_factory=time.monotonic)
    touched: float = field(default_factory=time.monotonic)  # last hook activity, for pruning
    aliases: list[str] = field(default_factory=list)  # message ids folded into this turn (steer / redirect)
    synthetic: bool = False  # a Hermes-generated turn (subagent results, process notice): no message to reply to
    agents: AgentBook = field(default_factory=AgentBook)  # delegated subagents, one timeline panel per batch
    background_refresh: Any = None  # TimerHandle of a pending refresh while background subagents still run
    final_phase: Phase | None = None  # set once the terminal card landed
    finalizing: bool = False  # claimed under the registry lock
    parked_at: float = 0.0  # monotonic; when a finished card started tracking background subagents
    card_index: int = 1  # which card of the turn is live (handoffs when the element budget runs out)
    todos: tuple[TodoItem, ...] = ()  # the agent's task list (Hermes' todo tool), latest revision
    outputs: tuple[str, ...] = ()  # names of the files the answer delivers, listed on the finished card

    # content of the whole turn, across cards
    tracker: ToolTracker = field(default_factory=ToolTracker)
    thoughts: str = ""
    answers: list[str] = field(default_factory=list)
    raw_answer: list[str] = field(default_factory=list)  # un-stripped deltas: MEDIA: directives live here
    last_was_answer: bool = False
    _reconcilable_answer: Entry | None = None
    timeline: list[Entry] = field(default_factory=list)
    _block_serial: int = field(default=0, init=False)
    blocks_offset: int = 0  # timeline entries already shown on earlier (sealed) cards
    notices: list[str] = field(default_factory=list)
    folded_at: float = 0.0  # monotonic time a mid-turn message was last folded in (its busy ack is redundant)
    memories: int | None = None  # memories Hermes recalled for the turn; 0 = recalled without a count
    route_tail: str = ""  # the subscription the newest request went to, to notice a switch
    stopping: bool = False  # the stop button / command is ending the turn
    retry_entry: Entry | None = None  # the line Hermes' retry countdown rewrites while it stays the newest
    provider: str = ""  # provider the turn is actually using, once telemetry has seen a request
    telemetry: Any = None  # details.TurnTelemetry
    final_footer: Footer | None = None
    sections: tuple[Section, ...] = ()
    elapsed_s: float | None = None

    # what earlier (sealed) cards already show
    steps_offset: int = 0
    steps_offset_failed: int = 0
    answers_offset: int = 0
    thoughts_offset: int = 0

    # the card being written
    client: CardKitClient | None = None
    channel: CardChannel | None = None
    card_msg_id: str | None = None
    card_started: float = 0.0  # monotonic
    pushed: dict[str, str] = field(default_factory=dict)  # element_id -> signature last sent
    inserted: set[str] = field(default_factory=set)  # optional elements that exist server side
    process_expanded: bool | None = None
    streaming_closed: bool = False
    stream_retry_after: float = 0.0
    stream_failures: int = 0
    rollover_retry_after: float = 0.0
    handoff_in_progress: bool = False
    handoff_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    recovery_attempts: int = 0
    resync_needed: bool = False  # a write's outcome is unknown; rebuild the card before the next diff

    # delivery bookkeeping
    create_task: asyncio.Future[Any] | ConcurrentFuture[Any] | None = None
    delivery_key: str = ""
    delivery_generation: int = 0
    delivery_status: DeliveryStatus = DeliveryStatus.NOT_SENT
    prior_seal_uncertain: bool = False
    delivery_notice_sent: bool = False
    ledger_unavailable: bool = False
    pending_split: str = ""  # "clarify" | "approval": seal after the interactive tool returns
    timer: asyncio.Task[None] | None = None

    flusher: Flusher | None = None
    guard: UnavailableGuard | None = None
    images: ImageResolver | None = None

    reviews: list[tuple[str, Any]] = field(default_factory=list)
    reviews_closed: bool = False
    reviews_lock: threading.Lock = field(default_factory=threading.Lock)
    lock: threading.RLock = field(default_factory=threading.RLock)
    thread_id: str | None = None
    reply_in_thread: bool = False

    @property
    def has_card(self) -> bool:
        return self.channel is not None

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started

    def mark_failed(self) -> None:
        self.state = State.FAILED

    def raw_text(self) -> str:
        return "".join(self.raw_answer)

    def _block_key(self) -> str:
        # A failed handoff can remove a marker from the middle of the timeline.
        serial = max(self._block_serial, len(self.timeline))
        self._block_serial = serial + 1
        return f"b{serial}"

    def _entry(self, kind: BlockKind) -> Entry:
        """The open entry of ``kind`` at the end of the timeline, or a new one (closing the previous)."""
        if self.timeline and self.timeline[-1].kind is kind and self.timeline[-1].ended is None:
            return self.timeline[-1]
        self.close_entry()
        entry = Entry(kind, self._block_key())
        self.timeline.append(entry)
        return entry

    def close_entry(self) -> None:
        if self.timeline and self.timeline[-1].ended is None:
            self.timeline[-1].ended = time.monotonic()

    def add_answer(self, text: str) -> None:
        """Append to the open answer segment, or start a new one after a tool/thought."""
        entry = self._entry(BlockKind.ANSWER)
        if entry.answer_index is None:
            entry.answer_index = len(self.answers)
            self.answers.append("")
        entry.text += text
        self.answers[entry.answer_index] = entry.text
        self.last_was_answer = True
        self._reconcilable_answer = entry

    def reconcile_final_answer(self, text: str) -> bool:
        """A trailing notice does not start a new answer. Tools, thoughts, and notes still do."""
        if not text:
            return False
        target = self._reconcilable_answer
        if (
            target is not None
            and target.answer_index is not None
            and target in self.timeline[self.blocks_offset:]
        ):
            self.answers[target.answer_index] = target.text = text
            return True
        self.add_answer(text)
        return True

    def clean_answers(self) -> None:
        """Synchronize card blocks with the resolved answers, leaving raw attachment deltas intact."""
        for index, answer in enumerate(self.answers):
            self.answers[index] = strip_media_directives(answer)
        for entry in self.timeline:
            if entry.answer_index is not None:
                entry.text = self.answers[entry.answer_index]

    @property
    def reply_route(self) -> ReplyRoute:
        target = self.anchor_id or self.message_id
        thread_id = self.thread_id
        if is_thread_id(self.anchor_id):
            thread_id = thread_id or self.anchor_id
            target = self.message_id
        elif is_thread_id(self.message_id):
            thread_id = thread_id or self.message_id
        return normalize_reply_route(
            self.chat_id,
            reply_to=None if self.synthetic else target,
            thread_id=thread_id,
            reply_in_thread=self.reply_in_thread,
        )

    @property
    def reply_target(self) -> str | None:
        """The message the card replies to; a synthetic turn has none and posts into the chat."""
        return self.reply_route.message_id

    def add_note(self, text: str, label: str = "") -> Entry:
        """A note in the timeline: a user message folded into the running turn, or (with ``label``) why a
        Hermes-generated turn exists. Its own closed block; the next answer starts fresh."""
        self.close_entry()
        entry = Entry(BlockKind.NOTE, self._block_key())
        entry.text, entry.label, entry.ended = text, label, time.monotonic()
        self.timeline.append(entry)
        self.last_was_answer = False
        self._reconcilable_answer = None
        return entry

    def add_job(self, job_id: str, description: str, command: str) -> None:
        """A background job the agent started detached: it outlives the turn, so the card names it."""
        self.close_entry()
        entry = Entry(BlockKind.JOB, self._block_key(), label=description, batch=job_id)
        entry.text, entry.ended = command, time.monotonic()
        self.timeline.append(entry)
        self.last_was_answer = False
        self._reconcilable_answer = None

    def add_error(self, summary: str, detail: str) -> None:
        """Why the turn failed, in a line, with Hermes' raw error text folded underneath."""
        self.close_entry()
        entry = Entry(BlockKind.ERROR, self._block_key(), label=summary)
        entry.text, entry.ended = detail, time.monotonic()
        self.timeline.append(entry)
        self.last_was_answer = False
        self._reconcilable_answer = None

    def add_notice(self, text: str) -> Entry:
        """A notice Hermes sent to the chat while this card runs (busy ack, memory recall, process receipt),
        kept in the timeline instead of a separate message. Returned so a later edit can rewrite it."""
        self.close_entry()
        entry = Entry(BlockKind.NOTE, self._block_key(), notice=True)
        entry.text, entry.ended = text, time.monotonic()
        self.timeline.append(entry)
        self.last_was_answer = False
        return entry

    def record_subagent(self, event_type: str, tool_name: str, preview: str, details: dict[str, Any]) -> bool:
        """A subagent event: update its record; the first event of a batch opens that batch's panel here."""
        batch = self.agents.apply(event_type, tool_name, preview, details)
        if batch is None:
            return False
        if not any(e.kind is BlockKind.AGENTS and e.batch == batch for e in self.timeline):
            self.close_entry()
            entry = Entry(BlockKind.AGENTS, self._block_key())
            entry.batch, entry.ended = batch, time.monotonic()
            self.timeline.append(entry)
            self.last_was_answer = False
            self._reconcilable_answer = None
        return True

    def add_agents_snapshot(self, book: AgentBook, batch: str) -> None:
        """Show another turn's finished batch here (the summary turn after background subagents complete)."""
        for key, record in book.records.items():
            if record.batch == batch:
                self.agents.records[key] = record
        self.close_entry()
        entry = Entry(BlockKind.AGENTS, self._block_key())
        entry.batch, entry.ended = batch, time.monotonic()
        self.timeline.append(entry)
        self.last_was_answer = False
        self._reconcilable_answer = None

    def add_thought(self, text: str) -> None:
        self.thoughts += text
        self.last_was_answer = False
        self._reconcilable_answer = None
        self._entry(BlockKind.THOUGHT).text += text

    def add_tool(self, record_id: int) -> None:
        """Place a tool record in the timeline once; consecutive tools share one block."""
        self.last_was_answer = False
        self._reconcilable_answer = None
        if any(record_id in e.tool_ids for e in self.timeline[self.blocks_offset:]):
            return
        self._entry(BlockKind.TOOLS).tool_ids.append(record_id)

    def _previous_tool_ids(self) -> set[int]:
        return {i for entry in self.timeline[:self.blocks_offset] for i in entry.tool_ids}

    def restore_pending(self, start: int, boundary: int, keys: set[str], marker: Entry | None) -> None:
        """Partition only the frozen card. Keep concurrent entries after the marker and backlog."""
        frozen = self.timeline[start:boundary]
        confirmed = [e for e in frozen if e.key not in keys]
        pending = [e for e in frozen if e.key in keys]
        self.blocks_offset = start + len(confirmed)
        self.timeline[start:boundary] = confirmed + pending
        if marker is not None:
            self.timeline.remove(marker)
            self.timeline.insert(self.blocks_offset, marker)

        # Keep answer indices and the text slices in the same order as the partitioned timeline.
        answers = [e for e in confirmed + pending if e.answer_index is not None]
        for index, entry in enumerate(answers, self.answers_offset - len(answers)):
            entry.answer_index = index
            self.answers[index] = entry.text
        self.answers_offset -= sum(e.answer_index is not None for e in pending)
        self.thoughts = "".join(e.text for e in self.timeline if e.kind is BlockKind.THOUGHT)
        self.thoughts_offset -= sum(len(e.text) for e in pending if e.kind is BlockKind.THOUGHT)

        # A tool can finish during the seal and appear again among the concurrent entries.
        moved = {i for e in pending for i in e.tool_ids}
        for entry in self.timeline[boundary + int(marker is not None):]:
            if entry.tool_ids:
                entry.tool_ids = [i for i in entry.tool_ids if i not in moved]
        previous = self._previous_tool_ids()
        self.steps_offset = len(previous)
        self.steps_offset_failed = sum(s.status is StepStatus.FAILED for s in self.tracker.steps_for(list(previous)))

    def blocks(self, *, finished: bool) -> tuple[Block, ...]:
        now = time.monotonic()
        out = []
        entries = self.timeline[self.blocks_offset:]
        for index, entry in enumerate(entries):
            is_open = not finished and entry.ended is None and index == len(entries) - 1
            end = entry.ended if entry.ended is not None else (None if is_open else now)
            elapsed = None if end is None else max(0.0, end - entry.started)
            if entry.kind is BlockKind.TOOLS and not is_open:
                # tool time only: the block stays "open" until the next text arrives, which is model time
                span = self.tracker.span(entry.tool_ids)
                elapsed = span if span is not None else elapsed
            out.append(Block(
                kind=entry.kind,
                key=entry.key,
                text=entry.text,
                steps=self.tracker.steps_for(entry.tool_ids) if entry.kind is BlockKind.TOOLS else (),
                elapsed_s=elapsed,
                open=is_open,
                label=entry.label,
                notice=entry.notice,
                agents=self.agents.views(entry.batch) if entry.kind is BlockKind.AGENTS else (),
                job=entry.batch if entry.kind is BlockKind.JOB else "",
            ))
        return tuple(out)

    def view(self, phase: Phase, *, continued: bool = False, finished: bool = False) -> TurnView:
        """Snapshot for the renderer: only what the *current* card owns."""
        if self.steps_offset:
            # Confirmed tools can be interleaved with pending ones in tracker order.
            previous = self._previous_tool_ids()
            shown = self.tracker.steps_for([
                i for e in self.timeline[self.blocks_offset:] for i in e.tool_ids if i not in previous
            ])
        else:
            shown = self.tracker.steps()
        footer = self.final_footer if finished and self.final_footer is not None else _live_footer(self)
        return TurnView(
            phase=phase,
            elapsed_s=self.elapsed_s if finished and self.elapsed_s is not None else self.elapsed,
            steps=shown,
            steps_before=self.steps_offset,
            steps_before_failed=self.steps_offset_failed,
            thoughts=self.thoughts[self.thoughts_offset:],
            answers=tuple(self.answers[self.answers_offset:]),
            notices=tuple(self.notices),
            footer=footer,
            sections=self.sections if finished else (),
            continued=continued,
            card_key=hashlib.sha1(f"{self.message_id}:{self.delivery_generation}".encode()).hexdigest()[:6],
            blocks=self.blocks(finished=finished or continued),
            running_s=None if finished else self.tracker.running_elapsed(),
            todos=self.todos,
            outputs=self.outputs if finished else (),
            retry_of="" if self.synthetic else (self.reply_target or ""),
        )


def _live_footer(session: Session) -> Footer:
    telemetry = session.telemetry
    return telemetry.footer() if telemetry is not None else Footer()

