"""Attach a card, split a turn across cards, and close the previous card."""

from __future__ import annotations

import contextlib
import json
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..card import render
from ..card.model import Phase, TurnView
from ..metrics import metrics
from ..transport import (
    CardChannel,
    CardKitClient,
    DeliveryStatus,
    FeishuAPIError,
    StreamingClosedError,
    classify_delivery_failure,
)
from ..transport.errors import CARDKIT_CONTENT_FAILED, is_definitely_rejected
from ..transport.ledger import IDEMPOTENCY_RETRY_WINDOW_SEC
from .state import Session

if TYPE_CHECKING:
    from .pipeline import Pipeline

_logger = logging.getLogger("hermes_lark_streaming")
_ROLLOVER_RETRY_SEC = 20.0


def signature(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class Rollover:
    def __init__(self, pipeline: Pipeline) -> None:
        self.pipeline = pipeline
        self.rt = pipeline.rt

    @staticmethod
    def _delivery_key(session: Session, generation: str, route: str) -> str:
        return f"stream:{session.message_id}:generation:{generation}:route:{route}"

    async def _attach(
        self,
        session: Session,
        client: CardKitClient,
        card: dict[str, Any],
        *,
        generation: str,
        reply_to: str | None,
        existing: CardChannel | None = None,
    ) -> tuple[CardChannel, str]:
        """Create the card entity and attach it to the chat with a restart-stable idempotency UUID.

        Returns ``(channel, message_id)``; an empty message id means the attach outcome is unknown.
        """
        ledger = self.rt.ledger
        route = "reply" if reply_to else "chat"
        key = self._delivery_key(session, generation, route)
        entry = await ledger.abegin(key, f"card.{route}")
        session.delivery_key, session.delivery_status = key, entry.status

        if entry.status is DeliveryStatus.DELIVERED and entry.card_id and entry.message_id:
            metrics.increment("delivery.recovered_delivered")
            return CardChannel(entry.card_id), entry.message_id
        if entry.status is DeliveryStatus.UNKNOWN and time.time() - entry.created_at >= IDEMPOTENCY_RETRY_WINDOW_SEC:
            # Reusing the UUID after Lark's one-hour dedup window could create a second card.
            session.delivery_status = DeliveryStatus.UNKNOWN
            metrics.increment("delivery.expired_unknown_held")
            return CardChannel(entry.card_id) if entry.card_id else (existing or CardChannel("")), ""

        channel = existing if existing is not None else (CardChannel(entry.card_id) if entry.card_id else None)
        if channel is None:
            try:
                channel = await client.create_card(card)
            except Exception:
                await ledger.afailed(key, DeliveryStatus.NOT_SENT)  # no message was attached; never left pending
                session.delivery_status = DeliveryStatus.NOT_SENT
                raise
            await ledger.acard_created(key, channel.card_id)
        try:
            if reply_to:
                message_id = await client.reply_card(
                    reply_to, channel, request_uuid=entry.request_uuid,
                    **({"reply_in_thread": True} if session.reply_route.reply_in_thread else {}),
                )
            else:
                message_id = await client.send_card_entity(session.chat_id, channel, request_uuid=entry.request_uuid)
        except Exception as exc:
            status = classify_delivery_failure(exc)
            await ledger.afailed(key, status, error_code=exc.code if isinstance(exc, FeishuAPIError) else 0)
            session.delivery_status = status
            metrics.increment(f"delivery.{status.value}")
            if status is DeliveryStatus.UNKNOWN:
                _logger.warning("card attach outcome unknown: msg=%s route=%s", session.message_id[:12], route)
                return channel, ""
            raise
        await ledger.adelivered(key, card_id=channel.card_id, message_id=message_id)
        session.delivery_status = DeliveryStatus.DELIVERED
        metrics.increment("delivery.delivered")
        return channel, message_id

    async def attach_with_fallback(
        self, session: Session, client: CardKitClient, card: dict[str, Any], *, generation: str, reply_to: str | None,
    ) -> tuple[CardChannel, str]:
        """Reply path, then a second reply with a new entity, then a plain chat send.

        Only a structured 230099 (content rejected, nothing created) enters the fallbacks; ambiguous
        outcomes never do.
        """
        try:
            return await self._attach(session, client, card, generation=generation, reply_to=reply_to)
        except FeishuAPIError as error:
            if error.code != CARDKIT_CONTENT_FAILED:
                raise
        try:
            return await self._attach(session, client, card, generation=f"{generation}-retry", reply_to=reply_to)
        except FeishuAPIError:
            if not session.reply_route.allows_standalone_fallback:
                raise
            previous = await self.rt.ledger.aget(self._delivery_key(session, f"{generation}-retry", "reply"))
            existing = CardChannel(previous.card_id) if previous and previous.card_id else None
            return await self._attach(
                session, client, card, generation=f"{generation}-standalone", reply_to=None, existing=existing,
            )

    def adopt(self, session: Session, channel: CardChannel, message_id: str, card: dict[str, Any]) -> None:
        """Make ``channel`` the active card and remember which elements it already contains."""
        prev_card_id = session.channel.card_id if session.channel is not None else None
        if prev_card_id != channel.card_id:
            session.recovery_attempts = 0
            session.resync_needed = False
        session.channel = channel
        session.card_msg_id = message_id or None
        session.card_started = time.monotonic()
        session.streaming_closed = False
        elements = card["body"]["elements"]
        session.pushed = {e["element_id"]: signature(e) for e in elements if e.get("element_id")}
        session.inserted = set(session.pushed)
        if message_id and self.rt.open_cards is not None:
            self.rt.open_cards.add(channel.card_id, session.chat_id, message_id)

    async def rollover(self, session: Session) -> bool:
        if not self.rt.settings.rollover:
            return False  # one card per turn; see flush for life after the streaming window
        if session.card_msg_id is None or not session.card_started or session.handoff_in_progress:
            return False
        now = time.monotonic()
        age = now - session.card_started
        if not (session.streaming_closed or age >= self.rt.settings.rollover_sec) or now < session.rollover_retry_after:
            return False
        if await self.pipeline.handoff(session, reason="closed" if session.streaming_closed else "time_limit"):
            return True
        session.rollover_retry_after = time.monotonic() + _ROLLOVER_RETRY_SEC
        return False

    async def overflow(self, session: Session, view: TurnView, elements: list[dict[str, Any]]) -> bool:
        if time.monotonic() < session.rollover_retry_after:
            return False  # let a rejected seal's backlog flush before attempting another split
        if len(view.blocks) <= 1 or render.count_elements(elements) <= render.ELEMENT_BUDGET:
            return False
        return await self.pipeline.handoff(session, reason="elements")

    async def handoff(self, session: Session, *, reason: str) -> bool:
        """Seal the current card (marked as continued) and keep streaming on a fresh one.

        The new card is created first, so a failure leaves the old card open and usable.
        """
        old_channel, client = session.channel, session.client
        if old_channel is None or client is None:
            return False
        generation = session.delivery_generation + 1
        prior = (session.delivery_key, session.delivery_status)
        # Freeze the old card and move all offsets together, without locking across I/O.
        with session.lock:
            session.clean_answers()
            live_view = self.pipeline._view(session)
            sealed_view = session.view(Phase.RUNNING, continued=True)
            old_offsets = (session.steps_offset, session.steps_offset_failed, session.answers_offset,
                           session.thoughts_offset, session.blocks_offset)
            session.steps_offset = session.tracker.count
            session.steps_offset_failed += sum(s.status.value == "failed" for s in sealed_view.steps)
            session.answers_offset, session.thoughts_offset = len(session.answers), len(session.thoughts)
            boundary = session.blocks_offset = len(session.timeline)
            tail = session.timeline[-1] if session.timeline else None
            ended = tail.ended if tail else None
            last_was_answer = session.last_was_answer
            session.close_entry()
            session.last_was_answer = False
            marker = None
            if reason != "prompt":
                marker = session.add_note("接上一张卡片", label=f"↪ 第 {session.card_index + 1} 张卡片")
        try:
            session.delivery_generation = generation  # render the marker with the new card's element id
            card = self.pipeline._initial_card(session)
            channel, message_id = await self.pipeline._attach_with_fallback(
                session, client, card, generation=str(generation), reply_to=session.reply_route.message_id,
            )
            if not message_id:
                raise RuntimeError("replacement card attach unconfirmed")
        except BaseException as exc:  # a cancelled handoff must roll back too, or content lands on no card
            session.delivery_generation = generation - 1
            session.delivery_key, session.delivery_status = prior
            with session.lock:
                (session.steps_offset, session.steps_offset_failed, session.answers_offset,
                 session.thoughts_offset, session.blocks_offset) = old_offsets
                # Entry equality is identity. Deltas and notices may now follow our marker.
                if marker is not None and marker in session.timeline:
                    session.timeline.remove(marker)
                if len(session.timeline) == boundary:
                    session.last_was_answer = last_was_answer
                    if tail is not None:
                        tail.ended = ended
            if not isinstance(exc, Exception):
                raise
            _logger.warning("card handoff failed; keeping the current card: msg=%s", session.message_id[:12],
                            exc_info=True)
            return False
        if reason != "prompt":
            session.card_index += 1
        if prior[1] is DeliveryStatus.UNKNOWN:
            session.prior_seal_uncertain = True

        def restore_pending() -> None:
            keys = self.pipeline.pending_block_keys(session, live_view)
            with session.lock:
                session.restore_pending(old_offsets[-1], boundary, keys, marker)
                session.rollover_retry_after = time.monotonic() + _ROLLOVER_RETRY_SEC

        try:
            await self._seal(session, client, old_channel, sealed_view, restore_pending)
        finally:
            self.adopt(session, channel, message_id, card)
            session.stream_failures, session.stream_retry_after = 0, 0.0
            if session.flusher is not None:
                session.flusher.request_reflush()
        _logger.info("card handoff: msg=%s reason=%s old=%s new=%s", session.message_id[:12], reason,
                     old_channel.card_id[:12], channel.card_id[:12])
        return True

    async def _seal(
        self, session: Session, client: CardKitClient, channel: CardChannel, view: TurnView,
        restore_pending: Callable[[], None],
    ) -> None:
        update_started = False
        try:
            card = render.render_final(view, self.pipeline.opts())
            if channel.streaming:
                try:
                    await client.close_streaming(channel)
                except StreamingClosedError:
                    channel.streaming = False
                except Exception:
                    _logger.warning("old card stream close failed; attempting seal", exc_info=True)
            update_started = True
            try:
                await client.update_card(channel, card)
            except Exception as exc:
                if is_definitely_rejected(exc):
                    _logger.warning("old card seal rejected", exc_info=True)
                    restore_pending()
                    return
                try:
                    await client.update_card(channel, card)
                except Exception:
                    # Even a rejected retry cannot rule out delivery of the first update.
                    _logger.warning("old card seal still unconfirmed after retry", exc_info=True)
                    session.prior_seal_uncertain = True
                    return
        except BaseException:
            if update_started:
                session.prior_seal_uncertain = True
            else:
                restore_pending()
            # Cancellation skips the flusher's normal post-flush scheduling.
            session.loop.call_soon(self.pipeline.schedule, session)
            raise
        if self.rt.open_cards is not None:
            self.rt.open_cards.remove(channel.card_id)

    async def handoff_for_prompt(self, session: Session) -> bool:
        """Clarify/approval: flush, then move the rest of the turn onto a fresh card."""
        session.handoff_in_progress = True
        try:
            if session.flusher is not None:
                await session.flusher.wait_for_flush()
                try:
                    await session.flusher.flush_now(lambda: self.pipeline.flush(session))
                except Exception:
                    _logger.debug("pre-handoff flush failed", exc_info=True)
            return await self.pipeline.handoff(session, reason="prompt")
        finally:
            session.handoff_in_progress = False

    async def mark_interrupted(self, client: CardKitClient, card_id: str) -> None:
        """Close a card left live by a turn that died with its gateway, keeping what it already shows.

        The old process's sequence counter is gone; a wall-clock second is above anything a turn uses
        (a few hundred writes), and the channel skips ahead on a conflict anyway.
        """
        channel = CardChannel(card_id, sequence=int(time.time()))
        partial = render.partial_for(render.interrupted_status())
        await client.batch_update(channel, [{"action": "partial_update_element", "params": {
            "element_id": render.STATUS_ID, "partial_element": partial,
        }}])
        with contextlib.suppress(Exception):  # already closed by Feishu after ten minutes, usually
            await client.close_streaming(channel)
