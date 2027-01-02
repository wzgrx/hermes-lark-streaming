"""Controller: the facade the hooks layer drives.

Hermes calls in from agent worker threads (deltas, tools) and from its event loop (completion). Every
public ``on_*`` method therefore only mutates session state under the session lock and then hops to the
loop with ``call_soon_threadsafe``; all card I/O happens in :class:`Pipeline` on the loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import threading
import time
import uuid
from collections.abc import Callable, Coroutine
from concurrent.futures import CancelledError
from concurrent.futures import Future as ConcurrentFuture
from pathlib import Path
from typing import Any

from ..card.model import Phase, TodoItem
from ..config import ConfigSource, hermes_home
from ..details import DetailsCollector, DetailsConfig, TurnTelemetry, observe_history
from ..details.account_catalog import ENDPOINTS as ENDPOINTS
from ..details.pool import bench_info as bench_info
from ..details.pool import pool_route as pool_route
from ..details.pool import pool_status as pool_status
from ..details.providers import short_name, with_canonical_provider
from ..metrics import metrics
from ..transport import CardKitClient, ClientConfig, DeliveryLedger
from ..transport.media import deliver_media_files as deliver_media_files
from ..transport.media import extract_media_paths as extract_media_paths
from ..transport.media import media_paths_to_deliver as media_paths_to_deliver
from ..transport.open_cards import OPEN_CARDS_FILE, OpenCards
from ..transport.reply_route import ReplyRoute
from ..transport.routing import BotRegistry
from . import jobs, turn_metadata
from .agents import SUBAGENT_EVENTS as SUBAGENT_EVENTS
from .background import BackgroundCoordinator
from .completion import CompletionRunner
from .notices import NoticeRouter
from .pipeline import Pipeline, Runtime, guard_for
from .quota_watch import QuotaWatcher
from .registry import SessionRegistry
from .state import Session, State
from .static import StaticDelivery
from .synthetic import delegation_batch, synthetic_note
from .turn_metadata import _int as _int
from .turn_metadata import _provider

_logger = logging.getLogger("hermes_lark_streaming")
_CARD_CREATION_WAIT_SEC = 10.0
_PROMPT_SPLIT_WAIT_SEC = _CARD_CREATION_WAIT_SEC * 2 + 30
_ABANDONED_SEC = 6 * 3600.0  # a turn silent this long has lost its completion
_SWEEP_INTERVAL_SEC = 300.0  # look for cards left live by a dead gateway at most this often
_ORPHAN_MIN_AGE_SEC = 120.0
_POOLED = {"opencode-go": short_name("opencode-go")}  # providers whose keys rotate in a Hermes pool
_PROMPTS_MAX = 128  # the text of recent turns, for their retry buttons (memory only)
_RETRY_GUARD_SEC = 120.0  # a second click on one card's retry within this window is ignored
_JOBS_MAX = 64
_WATCH_EVERY_SEC = 600.0  # how often the Go 5-hour windows are read for the spike alert
_SPIKE_POINTS = 10.0  # a rise this large ...
_SPIKE_WINDOW_SEC = 1800.0  # ... within this long is a spike
_ALERT_GAP_SEC = 3600.0  # one alert per key per hour
_BACKGROUND_REFRESH_SEC = 5.0  # a finished card re-renders at most this often while its subagents run
_STARTED = frozenset({"running", "started", "tool.started"})


class Controller:
    def __init__(self, home: Path | None = None) -> None:
        self.home = (home or hermes_home()).resolve()
        self.source = ConfigSource(self.home)
        self._bots = BotRegistry.from_config(self.source.settings().bots)
        self._clients: dict[str, CardKitClient] = {}
        self._client_lock = threading.Lock()
        self._registry = SessionRegistry()
        self._sessions = self._registry.sessions
        self._by_key = self._registry.by_key
        self._fallback = self._registry.fallback
        self._interrupts = self._registry.interrupts
        self._parked = self._registry.parked
        self._background = self._parked
        self._synthetic = self._registry.synthetic
        self._revive_lock = self._registry.lock
        self._jobs: dict[str, jobs.Job] = {}  # background jobs the agent detached, by id
        self._watch: Any = None  # the quota spike watch task, started with the first turn
        self._usage_seen: dict[str, list[tuple[float, float]]] = {}  # key label -> (when, 5h used %)
        self._alerted: dict[str, float] = {}
        self._prompts: dict[str, tuple[ReplyRoute, str]] = {}
        self._retried: dict[str, float] = {}  # turn -> when its retry button last resent it
        self._retry_anchor: dict[str, ReplyRoute] = {}  # retry click -> original reply route
        self._loop: asyncio.AbstractEventLoop | None = None
        self.details_config = DetailsConfig.from_mapping(self.source.settings().details)
        self.collector = DetailsCollector(self.details_config)
        self.ledger = DeliveryLedger()
        self.open_cards = OpenCards(self.home / "state" / OPEN_CARDS_FILE)
        self.pipeline = Pipeline(Runtime(self.source, self.ledger, self._client_for, self.collector,
                                         open_cards=self.open_cards))
        self._swept_at: float | None = None
        self.static = StaticDelivery(self.ledger, self._client_for)
        self._notices = NoticeRouter(self)

        self._quota = QuotaWatcher(self)
        self._completion = CompletionRunner(self)
        self._coordinator = BackgroundCoordinator(self)

    @property
    def enabled(self) -> bool:
        if not self.source.settings().enabled:
            return False
        app_id, secret, _ = self.source.credentials()
        return bool((app_id and secret) or self._bots.resolve(""))

    async def _client_for(self, chat_id: str) -> CardKitClient:
        """One immutable client per configured bot; an exact chat binding wins over the default."""
        bot = self._bots.resolve(chat_id)
        key = bot.bot_id if bot else "default"
        with self._client_lock:
            client = self._clients.get(key)
            if client is not None:
                return client
            if bot is not None:
                app_id, secret = bot.credentials()
                base = bot.base_url
            else:
                app_id, secret, base = self.source.credentials()
            if not app_id or not secret:
                raise RuntimeError(f"feishu credentials for bot {key!r} are not configured")
            client = CardKitClient(ClientConfig(app_id=app_id, app_secret=secret, base_url=base))
            self._clients[key] = client
            return client

    def _get_loop(self) -> asyncio.AbstractEventLoop | None:
        try:
            self._loop = asyncio.get_running_loop()
            return self._loop
        except RuntimeError:
            pass
        loop = self._loop
        return loop if loop is not None and not loop.is_closed() else None

    def _fire(self, coro: Coroutine[Any, Any, Any], loop: asyncio.AbstractEventLoop) -> Any:
        try:
            future = asyncio.run_coroutine_threadsafe(coro, loop)
        except Exception:
            coro.close()
            _logger.debug("scheduling failed", exc_info=True)
            return None
        future.add_done_callback(self._log_failure)
        return future

    @staticmethod
    def _log_failure(future: ConcurrentFuture[Any]) -> None:
        try:
            future.result()
        except (asyncio.CancelledError, CancelledError):
            return
        except Exception:
            _logger.warning("background task failed", exc_info=True)

    def _wake(self, session: Session) -> None:
        """Ask the loop for a throttled flush; safe from any thread."""
        with contextlib.suppress(RuntimeError):  # loop closed during shutdown
            session.loop.call_soon_threadsafe(self.pipeline.schedule, session)

    def _active(self, message_id: str) -> Session | None:
        session = self._sessions.get(message_id)
        if session is None or session.state.terminal:
            return None
        if session.guard is not None and session.guard.should_skip("hook"):
            return None
        session.touched = time.monotonic()
        return session

    def _live(self, message_id: str) -> Session | None:
        """The running session for a content event, opening a card for a turn whose start was missed."""
        return self._active(message_id) or self._revive(message_id)

    def _revive(self, message_id: str) -> Session | None:
        """A turn streams under the id of one that already finished in this chat, without a start event
        (Hermes ran a queued follow-up or a notice under the old anchor). Give it a card instead of letting
        the reply fall back to plain text. Ids never seen here stay native."""
        if not message_id or not self.enabled:
            return None
        with self._revive_lock:
            if (session := self._active(message_id)) is not None:
                return session
            loop = self._get_loop()
            if loop is None or (seen := self._registry.take_recent_route(message_id)) is None:
                return None
            chat_id, session_key, anchor_id, thread_id, reply_in_thread = seen
            session = self._new_session(
                message_id, chat_id, loop, anchor_id=anchor_id, session_key=session_key,
                thread_id=thread_id, reply_in_thread=reply_in_thread,
            )
            session.create_task = self._fire(self.pipeline.create(session), loop)
            metrics.increment("session.revived")
            _logger.info("session revived: msg=%s chat=%s", message_id[:12], chat_id[:12])
            return session

    def _new_session(
        self, message_id: str, chat_id: str, loop: asyncio.AbstractEventLoop, *,
        anchor_id: str | None, session_key: str | None, thread_id: str | None = None, reply_in_thread: bool = False,
    ) -> Session:
        session = Session(
            message_id, chat_id, loop, anchor_id=anchor_id, session_key=session_key,
            thread_id=thread_id, reply_in_thread=reply_in_thread,
        )
        session.telemetry = TurnTelemetry()
        session.flusher = self.pipeline.new_flusher(session)
        session.guard = guard_for(session, lambda: self._on_terminated(session))
        self._registry.register(session)
        self.collector.request(chat_id=chat_id)
        return session

    def _on_terminated(self, session: Session) -> None:
        """The reply anchor or card message vanished: stop writing and let Hermes deliver natively."""
        session.state = State.ABORTED
        if session.flusher is not None:
            session.flusher.mark_completed()

    def _drop(self, session: Session) -> None:
        self._registry.drop(session)
        if session.flusher is not None:
            session.flusher.mark_completed()
        self.pipeline.stop_timer(session)
        if session.images is not None:
            session.images.cancel_pending()

    def _prune(self) -> None:
        """Forget finished sessions after ``card_ttl_sec``. A running turn is never cut short for its age
        (agent tasks run for hours); only one silent for ``_ABANDONED_SEC`` has lost its completion, and
        its card is closed as stopped instead of being left spinning."""
        ttl = self.source.settings().card_ttl_sec
        finished, abandoned = self._registry.prune(ttl, _ABANDONED_SEC)
        for session in finished:
            self._drop(session)
        for session in abandoned:
            idle = time.monotonic() - session.touched
            _logger.warning("closing abandoned session: msg=%s idle=%.0fs", session.message_id[:12], idle)
            self._fire(self._abandon(session), session.loop)

    async def _sweep_open_cards(self) -> None:
        await self._completion._sweep_open_cards()

    async def _abandon(self, session: Session) -> None:
        await self._completion._abandon(session)

    def on_message_started(
        self, *, message_id: str | None, chat_id: str, anchor_id: str | None = None, session_key: str | None = None,
        text: str = "", thread_id: str | None = None, reply_in_thread: bool = False,
    ) -> None:
        if not self.enabled:
            return
        synthetic = None
        if not message_id:
            # A Hermes-generated turn (subagent batch results, a background process notice) has no message.
            # The known kinds get a card of their own, posted into the chat; anything else stays native.
            synthetic = synthetic_note(text)
            if synthetic is None or not session_key or not chat_id:
                metrics.increment("session.keyless_native_fallback")
                return
            message_id = f"synthetic-{uuid.uuid4().hex[:16]}"
            anchor_id = None
        retried = self._retry_anchor.pop(message_id, None)
        if retried is not None:
            anchor_id = retried.message_id
            thread_id = retried.thread_id or thread_id
            reply_in_thread = retried.reply_in_thread or reply_in_thread
        with self._registry.lock:
            existing = self._sessions.get(message_id)
            if existing is not None:
                if not existing.state.terminal:
                    return
                del self._sessions[message_id]  # a queued follow-up may reuse a finished id
        notice = synthetic_note(text) if synthetic is None else None
        self._prune()
        loop = self._get_loop()
        if loop is None:
            _logger.warning("no event loop available, skipping: msg=%s", message_id[:12])
            return
        now = time.monotonic()
        if self._swept_at is None or now - self._swept_at >= _SWEEP_INTERVAL_SEC:
            self._swept_at = now
            self._fire(self._sweep_open_cards(), loop)
        if self._watch is None and self._alert_chat():
            self._watch = self._fire(self._quota_watch(), loop)
        reply = anchor_id if anchor_id and anchor_id != message_id else None
        session = self._new_session(
            message_id, chat_id, loop, anchor_id=reply, session_key=session_key,
            thread_id=thread_id, reply_in_thread=reply_in_thread,
        )
        if notice is None and not message_id.startswith(("om_", "synthetic-")) and not reply:
            # Hermes names some generated turns by an internal identity (a delegation completion is
            # '["async_delegation","deleg_…",""]'): there is no Feishu message to reply to
            session.synthetic = True
        if notice is not None:
            # A Hermes notice anchored to an old message: say what it is and post it, don't quote that message
            session.synthetic = True
            session.add_note(notice[1], label=notice[0])
        if synthetic is not None and session_key:
            session.synthetic = True
            session.add_note(synthetic[1], label=synthetic[0])
            with self._registry.lock:
                self._synthetic[session_key] = message_id
            found = self._registry.summary_batch(chat_id, delegation_batch(text))
            if found is not None:
                session.add_agents_snapshot(found[1], found[0])  # what the subagents did, above the summary
        if retried is None and synthetic is None and text.strip() and chat_id:
            self._prompts[message_id] = (session.reply_route, text)
            while len(self._prompts) > _PROMPTS_MAX:
                del self._prompts[next(iter(self._prompts))]
        session.create_task = self._fire(self.pipeline.create(session), loop)
        _logger.info("session created: msg=%s chat=%s", message_id[:12], chat_id[:12])

    def on_todos(self, *, message_id: str, todos: list[TodoItem]) -> bool:
        """The agent rewrote its task list (Hermes' todo tool): show the newest revision."""
        if not self.enabled or (session := self._active(message_id)) is None:
            return False
        with session.lock:
            session.todos = tuple(todos)
        self._wake(session)
        return True

    def on_subagent_event(
        self, *, message_id: str | None, event_type: str, tool_name: str = "", preview: str = "",
        details: dict[str, Any] | None = None,
    ) -> bool:
        return self._coordinator.on_subagent_event(
            message_id=message_id, event_type=event_type, tool_name=tool_name, preview=preview, details=details,
        )

    def _schedule_refresh(self, session: Session, urgent: bool) -> None:
        self._coordinator._schedule_refresh(session, urgent)

    def _start_refresh(self, session: Session) -> None:
        self._coordinator._start_refresh(session)

    async def _refresh(self, session: Session) -> None:
        await self._coordinator._refresh(session)

    def synthetic_id_for(self, session_key: str | None) -> str | None:
        """Hooks of a Hermes-generated turn carry no message id; its session key names the card instead."""
        return self._synthetic.get(session_key) if session_key else None

    on_turn_folded = turn_metadata.on_turn_folded
    retry_prompt = turn_metadata.retry_prompt

    def stop_job(self, *, job_id: str, chat_id: str) -> bool:
        return self._quota.stop_job(job_id=job_id, chat_id=chat_id)

    async def _stop_job(self, job: jobs.Job, chat_id: str) -> None:
        await self._quota._stop_job(job, chat_id)

    def _alert_chat(self) -> str:
        return self._quota._alert_chat()

    async def _quota_watch(self) -> None:
        await self._quota._quota_watch()

    async def _check_quota(self, now: float | None = None) -> None:
        await self._quota._check_quota(now)

    def _rolling_usage(self) -> list[tuple[str, float]]:
        return self._quota._rolling_usage()

    async def _send_spike_alert(self, label: str, low: float, used: float, since: float, now: float) -> None:
        await self._quota._send_spike_alert(label, low, used, since, now)

    async def on_outbound(
        self, *, chat_id: str, content: str, reply_to: str | None = None, thread_id: str | None = None,
        reply_in_thread: bool = False, metadata: dict[str, Any] | None = None,
    ) -> str | None:
        return await self._notices.on_outbound(
            chat_id=chat_id, content=content, reply_to=reply_to, thread_id=thread_id,
            reply_in_thread=reply_in_thread, metadata=metadata,
        )

    def on_outbound_text(
        self, *, chat_id: str, content: str, reply_to: str | None = None, thread_id: str | None = None,
        reply_in_thread: bool = False, metadata: dict[str, Any] | None = None,
    ) -> str | None:
        return self._notices.on_outbound_text(
            chat_id=chat_id, content=content, reply_to=reply_to, thread_id=thread_id,
            reply_in_thread=reply_in_thread, metadata=metadata,
        )

    def on_outbound_edit(self, *, message_id: str, content: str) -> bool:
        return self._notices.on_outbound_edit(message_id=message_id, content=content)

    def on_outbound_delete(self, *, message_id: str) -> bool:
        return self._notices.on_outbound_delete(message_id=message_id)

    on_thinking = turn_metadata.on_thinking
    on_reasoning = turn_metadata.on_reasoning
    on_answer = turn_metadata.on_answer

    def on_tool_update(
        self, *, message_id: str, tool_name: str, status: str, detail: str = "",
        result: Any = None, is_error: Any = None, command: str = "",
    ) -> bool:
        return self._coordinator.on_tool_update(
            message_id=message_id, tool_name=tool_name, status=status, detail=detail, result=result,
            is_error=is_error, command=command,
        )

    _take_pending_split = staticmethod(BackgroundCoordinator._take_pending_split)

    def _split_blocking(self, session: Session) -> None:
        self._coordinator._split_blocking(session)

    async def _split(self, session: Session) -> None:
        await self._coordinator._split(session)

    def on_aborted(self, *, message_id: str) -> None:
        self._completion.on_aborted(message_id=message_id)

    async def on_session_aborted(self, *, session_key: str) -> bool:
        return await self._completion.on_session_aborted(session_key=session_key)

    def on_loop_stopped(self, *, session_key: str | None = None, reason: str = "") -> None:
        self._completion.on_loop_stopped(session_key=session_key, reason=reason)

    def on_interrupted(
        self, *, old_message_id: str, new_message_id: str, chat_id: str, anchor_id: str | None = None,
        session_key: str | None = None, thread_id: str | None = None, reply_in_thread: bool = False,
    ) -> None:
        if not self.enabled:
            return
        old = self._active(old_message_id)
        session_key = session_key or (old.session_key if old is not None else None)
        if old is not None:
            if old.chat_id == chat_id and not thread_id:
                thread_id = old.reply_route.thread_id
                reply_in_thread = reply_in_thread or old.reply_in_thread
            self._finish_later(old, Phase.STOPPED)
        existing = self._sessions.get(new_message_id)
        if existing is None or existing.state.terminal:
            loop = self._get_loop()
            if loop is not None:
                reply = anchor_id if anchor_id and anchor_id != new_message_id else None
                session = self._new_session(
                    new_message_id, chat_id, loop, anchor_id=reply, session_key=session_key,
                    thread_id=thread_id, reply_in_thread=reply_in_thread,
                )
                session.create_task = self._fire(self.pipeline.create(session), loop)
        self._registry.redirect(old_message_id, new_message_id)

    def on_approval_enter(self, *, message_id: str) -> None:
        self._coordinator.on_approval_enter(message_id=message_id)

    def on_approval_settled(self, *, message_id: str | None = None, session_key: str | None = None) -> None:
        self._coordinator.on_approval_settled(message_id=message_id, session_key=session_key)

    def on_clarify_enter(self, *, message_id: str, chat_id: str | None = None, session_key: str | None = None) -> None:
        self._coordinator.on_clarify_enter(message_id=message_id, chat_id=chat_id, session_key=session_key)

    def on_clarify_exit(self, *, message_id: str, chat_id: str | None = None, session_key: str | None = None) -> None:
        self._coordinator.on_clarify_exit(message_id=message_id, chat_id=chat_id, session_key=session_key)

    def _close_late_card(self, session: Session) -> None:
        self._completion._close_late_card(session)

    async def _wait_creation(self, session: Session, *, close_on_timeout: bool = True) -> bool:
        return await self._completion._wait_creation(session, close_on_timeout=close_on_timeout)

    def _need_text_fallback(self, session: Session, *extra_ids: str) -> None:
        metrics.increment("card.text_fallback")
        self._registry.mark_text_fallback(session, *extra_ids)

    def consume_text_fallback(self, message_id: str) -> bool:
        """Whether the gateway should undo ``already_sent`` and deliver plain text itself."""
        return self._registry.consume_text_fallback(message_id)

    def consume_synthetic_fallback(self, session_key: str) -> bool:
        return self._registry.consume_synthetic_fallback(session_key)

    _footer_for = turn_metadata._footer_for
    _line_states = turn_metadata._line_states
    _when = turn_metadata._when
    _failure_summary = turn_metadata._failure_summary
    _note_route_switch = turn_metadata._note_route_switch
    _route_with_keys = turn_metadata._route_with_keys

    async def on_completed_wait(
        self, *, message_id: str | None, answer: str = "", is_error: bool = False,
        duration: float = 0.0, model: str = "",
        tokens: dict[str, Any] | None = None, context: dict[str, Any] | None = None, deliver_all_media: bool = False,
        partial: bool = False, answer_kept: bool | None = None, completed: bool | None = True,
        answer_text: str | None = None, runtime_reply: bool = False, error: str | None = None,
        output_capped: bool = False, outcome_out: dict[str, Any] | None = None,
    ) -> bool:
        return await self._completion.on_completed_wait(
            message_id=message_id, answer=answer, is_error=is_error, duration=duration, model=model, tokens=tokens,
            context=context, deliver_all_media=deliver_all_media, partial=partial, answer_kept=answer_kept,
            completed=completed, answer_text=answer_text, runtime_reply=runtime_reply, error=error,
            output_capped=output_capped, outcome_out=outcome_out,
        )

    async def _finish(self, session: Session, phase: Phase) -> bool:
        return await self._completion._finish(session, phase)

    def _finish_later(self, session: Session, phase: Phase) -> None:
        self._completion._finish_later(session, phase)

    async def _finish_after_creation(self, session: Session, phase: Phase) -> bool:
        return await self._completion._finish_after_creation(session, phase)

    async def _deliver_media(self, session: Session, answer: str, *, gateway_delivers: bool) -> bool:
        return await self._completion._deliver_media(session, answer, gateway_delivers=gateway_delivers)

    def defer_background_review(self, *, message_id: str, text: str, sender: Callable[[str], Any]) -> bool:
        return self._notices.defer_background_review(message_id=message_id, text=text, sender=sender)

    # ------------------------------------------------------------------ telemetry

    def observe(self, event: str, payload: dict[str, Any], *, session_key: str | None = None) -> bool:
        """Provider/auxiliary request events from Hermes' observer hooks, bound by session key."""
        payload = with_canonical_provider(payload)  # one product id per subscription, whatever Hermes calls it
        try:
            observe_history(self.details_config, event, payload)
        except Exception:
            _logger.debug("history observation failed", exc_info=True)
        session = self._by_key.get(session_key or "")
        if session is None or session.telemetry is None or session.state.terminal:
            return False
        # The pre-request payload may be truncated; execution middleware still carries the reasoning controls.
        observed = (session.telemetry.observe_execution(payload) if event == "llm_execution"
                    else session.telemetry.observe(event, payload))
        if not observed:
            return False
        if event == "pre_api_request":
            self._note_route_switch(session)
        provider = _provider(session)
        if provider and provider != session.provider:
            # Account readers are per provider, so they can only start once the turn's provider is known.
            # Observer hooks run on agent worker threads and the readers start asyncio tasks: hop to the loop.
            session.provider = provider
            request = functools.partial(self.collector.request, chat_id=session.chat_id, provider=provider)
            with contextlib.suppress(RuntimeError):  # loop closed during shutdown
                session.loop.call_soon_threadsafe(request)
        self._wake(session)
        return True

    # ------------------------------------------------------------------ static deliveries

    def on_cron_deliver(
        self, *, chat_id: str, content: str, loop: asyncio.AbstractEventLoop | None, task_name: str = "",
        run_time: str = "", job_id: str = "", media_files: object = None, execution_id: str = "",
        force_document: bool = False,
    ) -> dict[str, object] | bool:
        return self._notices.on_cron_deliver(
            chat_id=chat_id, content=content, loop=loop, task_name=task_name, run_time=run_time,
            job_id=job_id, media_files=media_files, execution_id=execution_id, force_document=force_document,
        )

    async def on_background_deliver(
        self, *, chat_id: str, preview: str, content: str, reply_to_message_id: str | None = None,
        thread_id: str | None = None, reply_in_thread: bool = False, metadata: dict[str, Any] | None = None,
    ) -> bool:
        return await self._notices.on_background_deliver(
            chat_id=chat_id, preview=preview, content=content, reply_to_message_id=reply_to_message_id,
            thread_id=thread_id, reply_in_thread=reply_in_thread, metadata=metadata,
        )


_controllers: dict[str, Controller] = {}
_controllers_lock = threading.Lock()


def get_controller() -> Controller:
    home = hermes_home().resolve()
    with _controllers_lock:
        controller = _controllers.get(str(home))
        if controller is None:
            controller = _controllers[str(home)] = Controller(home)
        return controller
