"""Session indexes shared by gateway callbacks and the event loop. No card I/O."""

from __future__ import annotations

import logging
import threading
import time

from .agents import AgentBook
from .state import Session, State

_logger = logging.getLogger("hermes_lark_streaming")
_RECENT_SEC = 1800.0  # how long a finished turn's ids still identify their chat (see ``_revive``)
_RECENT_MAX = 256
_RecentRoute = tuple[str, str | None, str | None, str | None, bool]


def _ids(session: Session) -> set[str]:
    return {session.message_id, *(key for key in (session.anchor_id, *session.aliases) if key)}


class SessionRegistry:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.sessions: dict[str, Session] = {}
        self.by_key: dict[str, Session] = {}
        self.fallback: dict[str, set[str]] = {}
        self.interrupts: dict[str, str] = {}
        self.parked: dict[str, Session] = {}
        self.synthetic: dict[str, str] = {}  # session key -> running message-less turn
        self._recent: dict[str, tuple[_RecentRoute, float]] = {}
        self._batches: dict[str, AgentBook] = {}  # recent background batches, for their summary turn's card
        self._last_batch: dict[str, tuple[str, AgentBook, float]] = {}  # chat -> newest background batch

    def register(self, session: Session) -> None:
        with self.lock:
            for key in _ids(session):
                self.sessions[key] = session
            if session.session_key:
                self.by_key[session.session_key] = session

    def bind_aliases(
        self, message_id: str | None, session_key: str | None, *aliases: str | None
    ) -> Session | None:
        with self.lock:
            session = self.sessions.get(message_id) if message_id else None
            if session is None and session_key:
                session = self.by_key.get(session_key)
            if session is None or session.state.terminal:
                return None
            for alias in aliases:
                if alias and self.sessions.get(alias) is not session:
                    self.sessions[alias] = session
                    session.aliases.append(alias)
            session.folded_at = time.monotonic()
            return session

    def redirect(self, old_message_id: str, new_message_id: str) -> None:
        with self.lock:
            self.interrupts[old_message_id] = new_message_id
            for key, value in list(self.interrupts.items()):
                if value == old_message_id:
                    self.interrupts[key] = new_message_id

    def completion_session(self, message_id: str) -> Session | None:
        return self.take_completion_session(message_id)[0]

    def take_completion_session(self, message_id: str) -> tuple[Session | None, Session | None]:
        """Return the completion target and any displaced session to clean up outside the lock."""
        with self.lock:
            redirected = self.interrupts.pop(message_id, None)
            old = self.sessions.get(message_id)
            if redirected is not None:
                target = self.sessions.get(redirected)
                if target is not None and (not target.state.terminal or target.state is State.FAILED):
                    if old is not None and old is not target:
                        self.drop(old)
                        return target, old
                    return target, None
            if old is not None and (not old.state.terminal or old.state is State.FAILED):
                return old, None
            return None, None

    def mark_text_fallback(self, session: Session, *extra_ids: str) -> None:
        with self.lock:
            keys = _ids(session)
            keys.update(key for key in extra_ids if key)  # completion may carry a pre-interrupt id
            # Only the fallback survives drop. Never route late deltas to a completed synthetic turn.
            if session.session_key and self.synthetic.get(session.session_key) == session.message_id:
                keys.add(f"synthetic-fallback:{session.session_key}")
            for key in keys:
                self.fallback[key] = keys

    def consume_synthetic_fallback(self, session_key: str) -> bool:
        return self.consume_text_fallback(f"synthetic-fallback:{session_key}")

    def consume_text_fallback(self, message_id: str) -> bool:
        with self.lock:
            keys = self.fallback.get(message_id)
            if keys is None:
                return False
            for key in keys:
                if self.fallback.get(key) is keys:  # a later turn may already own this alias
                    del self.fallback[key]
            return True

    def take_recent(self, message_id: str) -> tuple[str, str | None] | None:
        route = self.take_recent_route(message_id)
        return route[:2] if route else None

    def take_recent_route(self, message_id: str) -> _RecentRoute | None:
        """Claim a finished id for a queued follow-up under the registry lock."""
        with self.lock:
            existing = self.sessions.get(message_id)
            if existing is not None and not existing.state.terminal:
                return None  # alive but skipping hooks (guard)
            seen = self._recent.pop(message_id, None)
            if seen is None or time.monotonic() - seen[1] > _RECENT_SEC:
                return None
            return seen[0]

    def drop(self, session: Session) -> None:
        with self.lock:
            now = time.monotonic()
            route = (session.chat_id, session.session_key, session.anchor_id,
                     session.reply_route.thread_id, session.reply_in_thread)
            for key in _ids(session):
                if not key.startswith("synthetic-"):
                    self._recent[key] = (route, now)
                if self.sessions.get(key) is session:
                    del self.sessions[key]
            while len(self._recent) > _RECENT_MAX:
                del self._recent[next(iter(self._recent))]
            if session.session_key and self.synthetic.get(session.session_key) == session.message_id:
                del self.synthetic[session.session_key]
            if session.session_key and self.by_key.get(session.session_key) is session:
                del self.by_key[session.session_key]
            for old, new in list(self.interrupts.items()):
                if new == session.message_id:
                    del self.interrupts[old]

    def prune(self, ttl: float, abandoned_sec: float) -> tuple[list[Session], list[Session]]:
        """Expire silent background tracking and return turns to drop or close on the loop."""
        now = time.monotonic()
        finished, abandoned = [], []
        with self.lock:
            for parked in set(self.parked.values()):
                if now - max(parked.touched, parked.parked_at) > abandoned_sec:
                    self.unpark(parked)
            for session in set(self.sessions.values()):
                idle = now - session.touched
                if session.state.terminal and idle > ttl:
                    finished.append(session)
                elif idle > max(ttl, abandoned_sec):
                    abandoned.append(session)
        return finished, abandoned

    def park(self, session: Session) -> None:
        """The turn ended but its background subagents still run: keep the card to update their panel."""
        with self.lock:
            for batch in session.agents.batches():
                self._batches[batch] = session.agents
                self._last_batch[session.chat_id] = (batch, session.agents, time.monotonic())
            while len(self._batches) > 16:
                del self._batches[next(iter(self._batches))]
            if session.channel is None or session.final_phase is None:
                return
            session.parked_at = time.monotonic()
            for key in _ids(session):
                self.parked[key] = session
        _logger.info("tracking background subagents: msg=%s", session.message_id[:12])

    def unpark(self, session: Session) -> None:
        with self.lock:
            for key in _ids(session):
                if self.parked.get(key) is session:
                    del self.parked[key]

    def summary_batch(self, chat_id: str, batch: str | None) -> tuple[str, AgentBook] | None:
        """The background batch a summary turn reports on. Hermes names the async batch and the live-progress
        batch with separate ids, so when the id does not match, the chat's newest batch (once) stands in: the
        summary turn arrives right after its batch finishes."""
        with self.lock:
            if batch and (book := self._batches.get(batch)) is not None:
                return batch, book
            last = self._last_batch.pop(chat_id, None)
            if last is not None and time.monotonic() - last[2] < 1800:
                return last[0], last[1]
            return None
