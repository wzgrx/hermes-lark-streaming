"""Card I/O for one session: create, stream, hand off to a fresh card, finalize.

Everything here runs on the gateway event loop. The :class:`Flusher` serializes flushes and the
:class:`CardChannel` serializes writes, so a card has exactly one writer.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

from ..card import render
from ..card.model import BlockKind, Phase, RenderOptions, TurnView
from ..config import ConfigSource, Settings
from ..metrics import metrics
from ..transport import (
    CardChannel,
    CardKitClient,
    DeliveryLedger,
    DeliveryLedgerError,
    DeliveryStatus,
    FeishuAPIError,
    Flusher,
    ImageResolver,
    StreamingClosedError,
    UnavailableGuard,
    classify_delivery_failure,
)
from ..transport.errors import CARDKIT_RATE_LIMITED, ElementNotFoundError
from ..transport.ledger import IDEMPOTENCY_RETRY_WINDOW_SEC
from ..transport.media import strip_media_directives
from ..transport.open_cards import OpenCards
from .rollover import Rollover, signature
from .state import Session, State

_logger = logging.getLogger("hermes_lark_streaming")

TICK_SEC = 3.0  # live clock refresh while a turn is running
_FINALIZE_ATTEMPTS = 3
_CLOSED_INTERVAL_SEC = 1.0  # flush interval once the streaming window closed (no typewriter)
_UNCERTAIN_NOTICE = (
    "⚠️ 卡片投递确认在网络响应阶段中断; 卡片可能已经送达。请先刷新当前会话, 再决定是否重试。\n"
    "Delivery confirmation was interrupted; refresh this chat before retrying."
)
_LEDGER_NOTICE = "⚠️ 本轮卡片投递记录暂不可读取。回复已暂停以避免重复发送。请检查本地投递账本后重试。"


@dataclass(eq=False)
class Runtime:
    """What the pipeline needs from its owner; replaced piecemeal in tests."""

    source: ConfigSource
    ledger: DeliveryLedger
    client_for: Callable[[str], Awaitable[CardKitClient]]
    details: Any  # details.Runtime: sections(), footer hooks
    open_cards: OpenCards | None = None  # live cards on disk, so a crashed turn's card can be closed later

    @property
    def settings(self) -> Settings:
        return self.source.settings()


class Pipeline:
    def __init__(self, runtime: Runtime) -> None:
        self.rt = runtime
        self._cards = Rollover(self)

    # ---------------------------------------------------------------- creation

    def new_flusher(self, session: Session) -> Flusher:
        flusher = Flusher(loop=session.loop)
        pressure = self.rt.settings.backpressure
        flusher.configure_adaptive(enabled=pressure.enabled, min_ms=pressure.min_ms, max_ms=pressure.max_ms)
        return flusher

    def _view(self, session: Session) -> TurnView:
        """The live view with answer text made card-safe: MEDIA directives stripped, known images swapped in."""
        view = session.view(Phase.RUNNING)
        blocks = tuple(
            replace(b, text=self._clean_answer(session, b.text)) if b.kind is BlockKind.ANSWER else b
            for b in view.blocks
        )
        return replace(view, blocks=blocks)

    def pending_block_keys(self, session: Session, view: TurnView) -> set[str]:
        """An earlier block can change after later blocks were confirmed (e.g. image resolution)."""
        opts = self.opts()
        pending = set()
        for block in view.blocks:
            elements = render.block_elements(replace(view, blocks=(block,)), opts, streaming=True)
            if any(session.pushed.get(e["element_id"]) != signature(e) for e in elements):
                pending.add(block.key)
        return pending

    @staticmethod
    def _clean_answer(session: Session, text: str) -> str:
        text = strip_media_directives(text)
        return session.images.resolve_images(text) if session.images is not None else text

    def _initial_card(self, session: Session) -> dict[str, Any]:
        return render.render_streaming(self._view(session), self.opts())

    def opts(self) -> RenderOptions:
        """Render options for this instant: Hermes' live ``show_tool_use`` can hide the process panel."""
        opts = self.rt.settings.render
        return opts if self.rt.source.show_tool_use else replace(opts, show_process=False)

    async def _attach_with_fallback(
        self, session: Session, client: CardKitClient, card: dict[str, Any], *, generation: str, reply_to: str | None,
    ) -> tuple[CardChannel, str]:
        return await self._cards.attach_with_fallback(session, client, card, generation=generation, reply_to=reply_to)

    async def create(self, session: Session) -> None:
        """Create and attach the first card, then open the session for streaming."""
        if session.state is not State.IDLE:
            return
        route = session.reply_route
        if route.thread_id and route.message_id is None:
            session.mark_failed()  # Only the native adapter can look up the topic anchor.
            return
        session.state = State.CREATING
        try:
            client = await self.rt.client_for(session.chat_id)
            session.client = client
            card = self._initial_card(session)
            channel, message_id = await self._attach_with_fallback(
                session, client, card, generation="0", reply_to=route.message_id,
            )
            self._cards.adopt(session, channel, message_id, card)
            session.images = ImageResolver(client=client, on_image_resolved=lambda: self.schedule(session))
            if not message_id and session.delivery_status is DeliveryStatus.UNKNOWN:
                await self._notify_uncertain(session)
            assert session.flusher is not None
            session.flusher.set_ready(True)
            if session.state is State.CREATING:
                session.state = State.STREAMING
            self._start_timer(session)
            self.schedule(session)
            _logger.info("card created: msg=%s card=%s delivery=%s", session.message_id[:12],
                         (channel.card_id or "")[:12], session.delivery_status.value)
        except DeliveryLedgerError:
            _logger.error("delivery ledger unavailable; holding the answer: msg=%s", session.message_id[:12],
                          exc_info=True)
            session.ledger_unavailable = True
            session.mark_failed()
        except FeishuAPIError:
            _logger.info("card creation rejected; yielding to the gateway", exc_info=True)
            session.mark_failed()
        except Exception:
            _logger.exception("card creation failed")
            session.mark_failed()

    async def _notify_uncertain(self, session: Session) -> None:
        if session.delivery_notice_sent:
            return
        key = f"stream:{session.message_id}:uncertain-notice"
        try:
            entry = await self.rt.ledger.abegin(key, "notice.unknown")
            if entry.status is DeliveryStatus.DELIVERED:
                session.delivery_notice_sent = True
                return
            expired = time.time() - entry.created_at >= IDEMPOTENCY_RETRY_WINDOW_SEC
            if entry.status is DeliveryStatus.UNKNOWN and expired:
                return
            assert session.client is not None
            message_id = await session.client.send_text(
                session.chat_id, _UNCERTAIN_NOTICE, reply_to=session.reply_target,
                request_uuid=entry.request_uuid,
            )
            await self.rt.ledger.adelivered(key, card_id="", message_id=message_id)
            session.delivery_notice_sent = True
        except DeliveryLedgerError:
            await self.notify_ledger_unavailable(session)
        except Exception as exc:
            code = exc.code if isinstance(exc, FeishuAPIError) else 0
            _logger.warning("uncertain-delivery notice failed: code=%s", code)

    async def notify_ledger_unavailable(self, session: Session) -> None:
        if session.delivery_notice_sent or session.client is None:
            return
        request_uuid = uuid.uuid5(
            uuid.NAMESPACE_URL, f"hermes-lark-streaming:ledger-unavailable:{session.chat_id}:{session.message_id}",
        ).hex
        try:
            await session.client.send_text(
                session.chat_id, _LEDGER_NOTICE, reply_to=session.reply_target,
                request_uuid=request_uuid,
            )
            session.delivery_notice_sent = True
        except Exception:
            _logger.exception("ledger-unavailable notice failed: msg=%s", session.message_id[:12])

    # ---------------------------------------------------------------- streaming

    def schedule(self, session: Session) -> None:
        """Request a throttled flush. Loop thread only (the controller hops threads first)."""
        flusher = session.flusher
        if flusher is None or session.state in (State.IDLE, State.CREATING) or session.state.terminal:
            return
        if session.handoff_in_progress or session.state is State.PAUSED:
            return
        if session.guard is not None and session.guard.should_skip("schedule"):
            return
        flusher.schedule_update(lambda: self.flush(session))

    def _start_timer(self, session: Session) -> None:
        if session.timer is None:
            session.timer = session.loop.create_task(self._tick(session))

    def stop_timer(self, session: Session) -> None:
        if session.timer is not None:
            session.timer.cancel()
            session.timer = None

    async def _tick(self, session: Session) -> None:
        try:
            while not session.state.terminal:
                await asyncio.sleep(TICK_SEC)
                if session.state is State.STREAMING:
                    self.schedule(session)
        except asyncio.CancelledError:
            return

    async def flush(self, session: Session) -> None:
        """Bring the live card up to the session: insert new blocks above the live line, patch panels,
        stream answer text. Elements only ever append or change, so a per-id diff is enough."""
        if session.state.terminal or session.channel is None:
            return
        if session.state is State.PAUSED:
            return
        if await self._maybe_rollover(session):
            return
        if session.streaming_closed and self.rt.settings.rollover:
            return
        if time.monotonic() < session.stream_retry_after:  # one backoff gate for every write, not just streams
            metrics.increment("cardkit.flush.backoff_skipped")
            if session.flusher is not None:
                session.flusher.request_reflush_after(session.stream_retry_after - time.monotonic())
            return
        channel, client = session.channel, session.client
        assert client is not None
        if session.resync_needed:  # an earlier write's outcome is unknown: replace the card from local state
            session.resync_needed = False
            session.recovery_attempts = 0
            await self._recover(session, "resync")
            return
        view = self._view(session)
        elements = render.streaming_elements(view, self.opts())
        if await self._cards.overflow(session, view, elements):
            return

        actions: list[dict[str, Any]] = []
        committed: dict[str, str] = {}
        streams: list[tuple[str, str, str]] = []
        present = set(session.inserted)
        todo = render.todo_id(view)  # once shown, the task list stays right above the live line
        for element in elements:
            element_id, sig = element["element_id"], signature(element)
            if element_id not in present:
                target = todo if todo in present and element_id != todo else render.STATUS_ID
                actions.append({"action": "add_elements", "params": {
                    "type": "insert_before", "target_element_id": target, "elements": [element],
                }})
                present.add(element_id)
                committed[element_id] = sig
            elif session.pushed.get(element_id) != sig:
                # Typewriter while Feishu's streaming window is open; after it closes (about ten minutes) the
                # same card keeps going with plain partial updates instead of handing over to a new card.
                if element["tag"] == "markdown" and element_id != render.STATUS_ID and not session.streaming_closed:
                    streams.append((element_id, element["content"], sig))  # typewriter, not a replace
                else:
                    actions.append({"action": "partial_update_element", "params": {
                        "element_id": element_id, "partial_element": render.partial_for(element),
                    }})
                    committed[element_id] = sig
        if actions:
            try:
                await client.batch_update(channel, actions)
            except StreamingClosedError:
                self._on_stream_closed(session)
                return
            except ElementNotFoundError:
                await self._recover(session, "batch_update")
                return
            except FeishuAPIError as exc:
                self._defer_retry(session, exc.code)
                return
            except Exception:
                # unknown outcome (timeout, connection reset): the channel already spent the sequence; an
                # add_elements may or may not have landed, so rebuild the card from local state next time
                self._defer_retry(session, 0)
                session.resync_needed = True
                return
            session.pushed.update(committed)
            session.inserted = present

        for element_id, content, sig in streams:
            if time.monotonic() < session.stream_retry_after:
                metrics.increment("cardkit.stream.backoff_skipped")
                return
            try:
                await client.update_element_content(channel, element_id, content or " ")
            except StreamingClosedError:
                self._on_stream_closed(session)
                return
            except ElementNotFoundError:
                await self._recover(session, "stream_element")
                return
            except FeishuAPIError as exc:
                self._defer_retry(session, exc.code)
                return
            except Exception:
                self._defer_retry(session, 0)
                return
            session.pushed[element_id] = sig
            session.stream_failures, session.stream_retry_after = 0, 0.0
        session.recovery_attempts = 0  # a clean flush: a later, unrelated element race may recover again

    def _on_stream_closed(self, session: Session) -> None:
        session.streaming_closed = True
        metrics.increment("cardkit.stream.closed_before_completion")
        if session.flusher is not None:
            # without the typewriter each update resends whole elements: once a second is plenty
            session.flusher.interval_sec = max(session.flusher.interval_sec, _CLOSED_INTERVAL_SEC)
            session.flusher.request_reflush()

    @staticmethod
    def _defer_retry(session: Session, code: int) -> None:
        session.stream_failures = min(16, session.stream_failures + 1)
        delay = min(30.0, 0.5 * (2 ** min(session.stream_failures - 1, 6)))
        if code == CARDKIT_RATE_LIMITED:
            delay = max(delay, 2.0)
        session.stream_retry_after = time.monotonic() + delay
        if session.flusher is not None:
            session.flusher.record_failure(rate_limited=code == CARDKIT_RATE_LIMITED)
            session.flusher.request_reflush_after(delay)  # the text that failed still has to arrive
        metrics.increment("cardkit.stream.retry_deferred")
        if session.stream_failures in (1, 4, 8):
            _logger.warning("card stream retry deferred: code=%s streak=%d delay=%.1fs",
                            code, session.stream_failures, delay)

    async def _recover(self, session: Session, operation: str) -> None:
        """A server-pruned element: rebuild the card once, then replay the local state."""
        assert session.channel is not None and session.client is not None
        if session.recovery_attempts >= 1:
            _logger.error("card element still missing after recovery: op=%s", operation)
            session.mark_failed()
            return
        session.recovery_attempts += 1
        try:
            card = self._initial_card(session)
            await session.client.update_card(session.channel, card)
            self._cards.adopt(session, session.channel, session.card_msg_id or "", card)
            session.stream_failures, session.stream_retry_after = 0, 0.0
            if session.flusher is not None:
                session.flusher.request_reflush()
        except Exception:
            _logger.exception("card element recovery failed: op=%s", operation)
            session.mark_failed()

    async def rollover(self, session: Session) -> bool:
        return await self._cards.rollover(session)

    _maybe_rollover = rollover

    async def handoff(self, session: Session, *, reason: str) -> bool:
        return await self._cards.handoff(session, reason=reason)

    async def handoff_for_prompt(self, session: Session) -> bool:
        return await self._cards.handoff_for_prompt(session)

    async def mark_interrupted(self, client: CardKitClient, card_id: str) -> None:
        await self._cards.mark_interrupted(client, card_id)

    async def refresh_finished(self, session: Session) -> None:
        """Re-render a finished card (background subagents kept reporting after its turn ended)."""
        channel, client = session.channel, session.client
        if channel is None or client is None or session.final_phase is None:
            return
        session.clean_answers()
        view = session.view(session.final_phase, finished=True)
        await client.update_card(channel, render.render_final(view, self.opts()))

    # ---------------------------------------------------------------- finalize

    async def finalize(self, session: Session, phase: Phase) -> bool:
        """Close streaming and replace the card with its terminal form. Returns whether it landed."""
        if session.guard is not None and session.guard.should_skip("finalize"):
            return False
        if session.flusher is not None:
            await session.flusher.wait_for_flush()
            session.flusher.mark_completed()
        self.stop_timer(session)
        if phase is not Phase.RUNNING:
            session.tracker.unconfirm_running()
        if session.images is not None:
            session.answers = [await self._resolve(session, t) for t in session.answers]
        session.clean_answers()
        view = session.view(phase, finished=True)
        card = render.render_final(view, self.opts())
        channel, client = session.channel, session.client
        if channel is None or client is None:
            return False
        closed = session.streaming_closed or not channel.streaming
        attach_status = session.delivery_status
        for attempt in range(_FINALIZE_ATTEMPTS):
            try:
                if not closed:
                    await client.close_streaming(channel)
                    closed = True
                await client.update_card(channel, card)
                session.delivery_status = attach_status
                session.state = {Phase.FAILED: State.FAILED, Phase.STOPPED: State.ABORTED}.get(phase, State.COMPLETED)
                session.final_phase = phase
                if self.rt.open_cards is not None:
                    self.rt.open_cards.remove(channel.card_id)
                metrics.increment("card.completed")
                _logger.info("card finalized: msg=%s card=%s phase=%s steps=%d failed=%d elapsed=%.1fs",
                             session.message_id[:12], channel.card_id[:12], phase.value, view.total_steps,
                             view.failed_steps, view.elapsed_s or 0.0)
                if session.delivery_status is DeliveryStatus.UNKNOWN or session.prior_seal_uncertain:
                    await self._notify_uncertain(session)
                return session.delivery_status is not DeliveryStatus.UNKNOWN
            except StreamingClosedError:
                closed = True
                session.streaming_closed = True
                continue
            except Exception as exc:
                _logger.warning("card finalize attempt %d failed: %s", attempt, type(exc).__name__, exc_info=True)
                if closed and classify_delivery_failure(exc) is DeliveryStatus.UNKNOWN:
                    # Keep ambiguity through cancellation, guard termination or a later rejection.
                    session.delivery_status = DeliveryStatus.UNKNOWN
                if session.guard is not None and session.guard.terminate("finalize", exc):
                    return False
                if attempt < _FINALIZE_ATTEMPTS - 1:
                    await asyncio.sleep(2 ** attempt)
        _logger.error("card finalize failed after %d attempts: card=%s", _FINALIZE_ATTEMPTS, channel.card_id[:12])
        session.mark_failed()
        metrics.increment("card.completion_failed")
        return False

    @staticmethod
    async def _resolve(session: Session, text: str) -> str:
        assert session.images is not None
        try:
            return await session.images.resolve_await(text)
        except Exception:
            _logger.debug("image resolve failed", exc_info=True)
            return text


def guard_for(session: Session, on_terminate: Callable[[], None]) -> UnavailableGuard:
    return UnavailableGuard(session.anchor_id or session.message_id, lambda: session.card_msg_id, on_terminate)
