"""Refresh parked subagents and coordinate prompt handoffs during tool calls."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any

from .state import Session, State

if TYPE_CHECKING:
    from .controller import Controller

_logger = logging.getLogger("hermes_lark_streaming")


class BackgroundCoordinator:
    def __init__(self, controller: Controller) -> None:
        self.ctl = controller

    def on_subagent_event(
        self, *, message_id: str | None, event_type: str, tool_name: str = "", preview: str = "",
        details: dict[str, Any] | None = None,
    ) -> bool:
        """A delegated child's progress, relayed through the parent turn's tool callback (worker threads)."""
        from .controller import SUBAGENT_EVENTS, time

        if not self.ctl.enabled or not message_id or event_type not in SUBAGENT_EVENTS:
            return False
        # Serialize lookup and recording with the finalizer's drop/park transition.
        with self.ctl._registry.lock:
            session = self.ctl._sessions.get(message_id)
            parked = session is None or (session.state.terminal and not session.finalizing)
            if parked:
                session = self.ctl._background.get(message_id)
            if session is None:
                return False
            with session.lock:
                if not session.record_subagent(event_type, tool_name, preview, details or {}):
                    return False  # let Hermes deliver the untracked child's failure notice
                session.touched = time.monotonic()
        if parked:
            urgent = event_type == "subagent.complete"
            with contextlib.suppress(RuntimeError):  # loop closed during shutdown
                session.loop.call_soon_threadsafe(self.ctl._schedule_refresh, session, urgent)
        elif not session.finalizing:
            self.ctl._wake(session)
        return True  # ours: Hermes' own subagent progress bubbles would duplicate the panel

    def _schedule_refresh(self, session: Session, urgent: bool) -> None:
        """Loop thread: coalesce refreshes; a finished subagent refreshes almost at once."""
        from .controller import _BACKGROUND_REFRESH_SEC

        delay = 0.5 if urgent else _BACKGROUND_REFRESH_SEC
        if session.background_refresh is not None:
            if not urgent:
                return
            session.background_refresh.cancel()
        session.background_refresh = session.loop.call_later(delay, self.ctl._start_refresh, session)

    def _start_refresh(self, session: Session) -> None:
        session.background_refresh = None
        session.loop.create_task(self.ctl._refresh(session))

    async def _refresh(self, session: Session) -> None:
        try:
            await asyncio.wait_for(self.ctl.pipeline.refresh_finished(session), timeout=30)
        except Exception:
            _logger.warning("background subagent refresh failed: msg=%s", session.message_id[:12], exc_info=True)
        if not session.agents.running:
            self.ctl._registry.unpark(session)
            _logger.info("background subagents done: msg=%s", session.message_id[:12])

    def on_tool_update(
        self, *, message_id: str, tool_name: str, status: str, detail: str = "",
        result: Any = None, is_error: Any = None, command: str = "",
    ) -> bool:
        from .controller import _JOBS_MAX, _STARTED, jobs

        if not self.ctl.enabled:
            return False
        session = self.ctl._live(message_id) if status in _STARTED else self.ctl._active(message_id)
        if session is None:
            return False
        split = ""
        job = jobs.detect(command, session.chat_id) if status in _STARTED and command else None
        if job is not None:
            self.ctl._jobs[job.id] = job
            while len(self.ctl._jobs) > _JOBS_MAX:
                del self.ctl._jobs[next(iter(self.ctl._jobs))]
            _logger.info("background job started: msg=%s job=%s %s", session.message_id[:12], job.id, job.label)
        with session.lock:
            if status in _STARTED:
                session.add_tool(session.tracker.start(tool_name, detail))
                if job is not None:
                    session.add_job(job.id, job.describe(), job.command)
            else:
                _, record = session.tracker.finish(tool_name, status, detail, result=result, is_error=is_error)
                session.add_tool(record)
                split = self.ctl._take_pending_split(session, tool_name)
        if split:
            self.ctl._split_blocking(session)
        else:
            self.ctl._wake(session)
        return True

    @staticmethod
    def _take_pending_split(session: Session, tool_name: str) -> str:
        pending = session.pending_split
        if pending == "clarify" and tool_name.strip().lower() != "clarify":
            _logger.warning("clarify split pending but tool %r did not match: msg=%s", tool_name,
                            session.message_id[:12])
            return ""
        if pending:
            session.pending_split = ""
            if pending == "approval":
                session.state = State.STREAMING
        return pending

    def _split_blocking(self, session: Session) -> None:
        """Move the rest of the turn to a fresh card before Hermes continues, bounded by a timeout."""
        from .controller import _PROMPT_SPLIT_WAIT_SEC

        if session.loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        coro = self.ctl._split(session)
        if running is session.loop:  # called on the loop itself: blocking would deadlock
            session.loop.create_task(coro)
            return
        future = self.ctl._fire(coro, session.loop)
        if future is None:
            return
        try:
            future.result(timeout=_PROMPT_SPLIT_WAIT_SEC)
        except Exception:
            _logger.warning("prompt split failed or timed out: msg=%s", session.message_id[:12], exc_info=True)
            future.cancel()

    async def _split(self, session: Session) -> None:
        if not await self.ctl._wait_creation(session, close_on_timeout=False):
            return
        async with session.handoff_lock:
            if not session.has_card or session.state.terminal or session.finalizing:
                return
            await self.ctl.pipeline.handoff_for_prompt(session)

    def on_approval_enter(self, *, message_id: str) -> None:
        if not self.ctl.enabled or (session := self.ctl._active(message_id)) is None:
            return
        session.pending_split = "approval"
        if session.state is State.STREAMING:
            session.state = State.PAUSED

    def on_approval_settled(self, *, message_id: str | None = None, session_key: str | None = None) -> None:
        if not self.ctl.enabled:
            return
        session = self.ctl._sessions.get(message_id or "") or self.ctl._by_key.get(session_key or "")
        if session is None:
            return
        with session.lock:
            if session.state is not State.PAUSED or session.pending_split != "approval":
                return
            session.state = State.STREAMING  # The tool completion still owns the pending split.
        self.ctl._wake(session)

    def on_clarify_enter(self, *, message_id: str, chat_id: str | None = None, session_key: str | None = None) -> None:
        if (not self.ctl.enabled or (session := self.ctl._active(message_id)) is None
                or session.state is not State.STREAMING):
            return
        session.state = State.PAUSED

    def on_clarify_exit(self, *, message_id: str, chat_id: str | None = None, session_key: str | None = None) -> None:
        if not self.ctl.enabled:
            return
        session = self.ctl._sessions.get(message_id)
        if session is None or session.state is not State.PAUSED:
            return  # already taken over by an interrupt
        session.pending_split = "clarify"
        session.state = State.STREAMING  # let the clarify tool's completion reach the card
