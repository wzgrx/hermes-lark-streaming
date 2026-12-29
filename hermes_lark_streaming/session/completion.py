"""Coordinate card creation, final delivery, and interrupted turns."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..card.model import Phase
from ..transport import DeliveryStatus
from .state import Session, State
from .text import strip_reasoning_tags

if TYPE_CHECKING:
    from .controller import Controller

_logger = logging.getLogger("hermes_lark_streaming")


class CompletionRunner:
    def __init__(self, controller: Controller) -> None:
        self.ctl = controller

    def _claim_finalizing(self, session: Session) -> bool:
        with self.ctl._registry.lock:
            if session.finalizing or session.final_phase is not None:
                return False
            # A streaming failure can still leave a visible card or deferred reviews.
            if session.state.terminal and session.state is not State.FAILED:
                return False
            session.finalizing = True
            return True

    def _close_late_card(self, session: Session) -> None:
        """Creation finished after the turn gave up on it (the answer went out as text): close the card."""
        if session.has_card:
            self.ctl._fire(self.ctl.pipeline.finalize(session, Phase.STOPPED), session.loop)

    async def _wait_creation(self, session: Session, *, close_on_timeout: bool = True) -> bool:
        from .controller import _CARD_CREATION_WAIT_SEC

        task = session.create_task
        if task is None:
            return True
        try:
            future = task if isinstance(task, asyncio.Future) else asyncio.wrap_future(task)
            # shielded: cancelling mid reply_card would leave a visible card nobody finalizes
            await asyncio.wait_for(asyncio.shield(future), timeout=_CARD_CREATION_WAIT_SEC)
            return True
        except TimeoutError:
            _logger.warning("card creation timed out: msg=%s", session.message_id[:12])
            if close_on_timeout:
                session.mark_failed()
                future.add_done_callback(lambda _f: self.ctl._close_late_card(session))
            return False
        except asyncio.CancelledError:
            if close_on_timeout:
                session.mark_failed()
            return False
        except Exception:
            _logger.debug("card creation task failed", exc_info=True)
            return False

    async def on_completed_wait(
        self, *, message_id: str | None, answer: str = "", is_error: bool = False,
        duration: float = 0.0, model: str = "",
        tokens: dict[str, Any] | None = None, context: dict[str, Any] | None = None, deliver_all_media: bool = False,
        partial: bool = False, answer_kept: bool = False, completed: bool = True,
    ) -> bool:
        """Finish the card and report whether it was delivered (the gateway then skips its own send)."""
        from .controller import extract_media_paths

        if not self.ctl.enabled or not isinstance(message_id, str) or not message_id:
            return False
        with self.ctl._registry.lock:
            session, superseded = self.ctl._registry.take_completion_session(message_id)
            claimed = session is not None and self._claim_finalizing(session)
        if superseded is not None:
            self.ctl._notices.flush_reviews(superseded, False, only_unclosed=True)
        if session is None:
            _logger.info("completion for unknown session: msg=%s", message_id[:12])
            return False
        if not claimed:
            return False
        _logger.info("completion: msg=%s has_card=%s state=%s error=%s", session.message_id[:12], session.has_card,
                     session.state.value, is_error)
        creation_ready = await self.ctl._wait_creation(session)
        if not creation_ready or not session.has_card or session.ledger_unavailable:
            held = session.ledger_unavailable or session.delivery_status is DeliveryStatus.UNKNOWN
            if session.ledger_unavailable:
                await self.ctl.pipeline.notify_ledger_unavailable(session)
            elif not session.has_card and not held:
                self.ctl._need_text_fallback(session, message_id)
            self.ctl._notices.flush_reviews(session, False)
            self.ctl._drop(session)
            return held
        # A FAILED session (writes kept failing mid-turn) still owns a visible card: one terminal update
        # usually lands and carries the whole answer; only if it does not does Hermes send text.

        phase = Phase.DONE
        if is_error:
            phase = Phase.FAILED
            # a one-line Chinese reason on top, Hermes' long (English) error text folded underneath
            with session.lock:
                session.add_error(self.ctl._failure_summary(session), strip_reasoning_tags(answer or ""))
        elif answer:
            final = strip_reasoning_tags(answer)
            if final:
                with session.lock:
                    if completed and not partial:
                        session.reconcile_final_answer(final)
                    elif not session.answers:
                        session.add_answer(final)
                    elif answer_kept:
                        session.reconcile_final_answer(final)
        if not is_error and (partial or not completed):
            phase = Phase.STOPPED
            with session.lock:
                note = "回答已中断,已保留部分内容。" if answer_kept or session.answers else "回答已中断。"
                if not any(entry.text == note for entry in session.timeline):
                    session.add_note(note)
        session.elapsed_s = duration if duration > 0 else None
        session.final_footer = self.ctl._footer_for(session, model, context)
        with contextlib.suppress(Exception):  # the file list is a courtesy; never block the card on it
            paths = dict.fromkeys([*extract_media_paths(session.raw_text()), *extract_media_paths(answer or "")])
            session.outputs = tuple(Path(p).name for p in paths)
        sent = await self._finish(session, phase, fallback_id=message_id)
        unknown = session.delivery_status is DeliveryStatus.UNKNOWN
        if (sent or unknown) and not is_error:
            await self.ctl._deliver_media(session, answer, gateway_delivers=not deliver_all_media)
        return sent or unknown or session.ledger_unavailable

    async def _finish(self, session: Session, phase: Phase, *, fallback_id: str | None = None) -> bool:
        from .controller import _provider

        delivered = False
        try:
            self.ctl._notices.close_reviews(session, embed=True)
            provider = _provider(session)
            await self.ctl.collector.finish(session.chat_id, provider)
            session.sections = self.ctl.collector.sections(
                session.telemetry.snapshot, chat_id=session.chat_id, provider=provider, terminal=True,
            ) if session.telemetry is not None else ()
            async with session.handoff_lock:
                delivered = await self.ctl.pipeline.finalize(session, phase)
            return delivered
        finally:
            self.ctl._notices.flush_reviews(session, delivered)
            if (
                fallback_id and not delivered and session.delivery_status is not DeliveryStatus.UNKNOWN
                and not session.ledger_unavailable and session.final_phase is None
                and not (session.guard and session.guard.terminated)
            ):
                # Dropping the session clears the synthetic id needed to register fallback.
                self.ctl._need_text_fallback(session, fallback_id)
            self.ctl._drop(session)
            if delivered and session.agents.running:
                self.ctl._registry.park(session)

    def _finish_later(self, session: Session, phase: Phase) -> None:
        if self._claim_finalizing(session):
            self._schedule_finish(session, phase)

    def _schedule_finish(self, session: Session, phase: Phase) -> None:
        if session.flusher is not None:
            session.flusher.mark_completed()
        self.ctl._fire(self.ctl._finish_after_creation(session, phase), session.loop)

    async def _finish_after_creation(self, session: Session, phase: Phase) -> bool:
        session.state = State.ABORTED if phase is Phase.STOPPED else session.state
        if not await self.ctl._wait_creation(session) or not session.has_card:
            self.ctl._notices.flush_reviews(session, False)
            self.ctl._drop(session)
            return False
        session.final_footer = self.ctl._footer_for(session, "", None)
        return await self.ctl._finish(session, phase)

    async def _deliver_media(self, session: Session, answer: str, *, gateway_delivers: bool) -> int:
        """Send ``MEDIA:`` attachments the gateway cannot see (best effort, never affects the card)."""
        from .controller import deliver_media_files, media_paths_to_deliver

        route = session.reply_route
        if route.thread_id and not route.message_id:
            return 0
        try:
            paths = media_paths_to_deliver(
                streamed=session.raw_text(), gateway_text=answer, gateway_delivers=gateway_delivers,
            )
            if not paths:
                return 0
            client = await self.ctl._client_for(session.chat_id)
            if route.reply_in_thread:
                return await deliver_media_files(
                    client, session.chat_id, paths, reply_to=route.message_id, reply_in_thread=True,
                )
            return await deliver_media_files(client, session.chat_id, paths, reply_to=route.message_id)
        except Exception:
            _logger.warning("media delivery failed: msg=%s", session.message_id[:12], exc_info=True)
            return 0

    def on_aborted(self, *, message_id: str) -> None:
        if not self.ctl.enabled:
            return
        with self.ctl._registry.lock:
            session = self.ctl._sessions.get(message_id)
            if session is None or not self._claim_finalizing(session):
                return
        self._schedule_finish(session, Phase.STOPPED)

    async def on_session_aborted(self, *, session_key: str) -> bool:
        if not self.ctl.enabled or not session_key:
            return False
        with self.ctl._registry.lock:
            session = self.ctl._by_key.get(session_key)
            if session is None or not self._claim_finalizing(session):
                return False
            self.ctl._by_key.pop(session_key)
            session.stopping = True  # Hermes' "⚡ stopped" ack would only repeat the card's own 已停止
        return await self.ctl._finish_after_creation(session, Phase.STOPPED)

    def on_loop_stopped(self, *, session_key: str | None = None, reason: str = "") -> None:
        if not self.ctl.enabled or not session_key:
            return
        with self.ctl._registry.lock:
            session = self.ctl._by_key.get(session_key)
            if session is None or not self._claim_finalizing(session):
                return
            session.state = State.ABORTED
            session.stopping = True
        self._schedule_finish(session, Phase.STOPPED)

    async def _sweep_open_cards(self) -> None:
        """Close cards a previous gateway (or a turn that lost its completion) left with the running look."""
        from .controller import _ORPHAN_MIN_AGE_SEC

        with self.ctl._registry.lock:
            live = {s.channel.card_id for s in self.ctl._sessions.values() if s.channel is not None}
        for card in self.ctl.open_cards.orphans(live, min_age=_ORPHAN_MIN_AGE_SEC):
            try:
                client = await self.ctl._client_for(card.chat_id)
                await asyncio.wait_for(self.ctl.pipeline.mark_interrupted(client, card.card_id), timeout=30)
            except Exception as exc:
                _logger.warning("closing interrupted card failed: card=%s error=%s", card.card_id[:12],
                                type(exc).__name__)
                self.ctl.open_cards.attempted(card, give_up_after=3)
            else:
                self.ctl.open_cards.remove(card.card_id)
                _logger.info("interrupted card closed: card=%s chat=%s", card.card_id[:12], card.chat_id[:12])

    async def _abandon(self, session: Session) -> None:
        try:
            if session.has_card and not session.state.terminal:
                await asyncio.wait_for(self.ctl.pipeline.finalize(session, Phase.STOPPED), timeout=30)
        except Exception:
            _logger.warning("abandoned card close failed: msg=%s", session.message_id[:12], exc_info=True)
        finally:
            self.ctl._drop(session)
