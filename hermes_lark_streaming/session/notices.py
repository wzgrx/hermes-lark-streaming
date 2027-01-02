"""Route Hermes notices, deferred reviews and standalone deliveries."""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..card.static import render_background, render_recovered
from ..metrics import metrics
from ..transport import DeliveryLedgerError, FeishuAPIError, classify_delivery_failure
from ..transport.reply_route import ReplyRoute, normalize_reply_route
from .state import Entry, Session, State
from .static import CronDeliveryOutcomeUnknown

if TYPE_CHECKING:
    from .controller import Controller

_logger = logging.getLogger("hermes_lark_streaming")
_NOTICE_MAX_CHARS = 400  # longer text (a /status reply, an answer) is never a notice
_NOTICE_MAX_LINES = 5  # newlines; six lines or more is content, not a notice
_NOTICE_IDS_MAX = 512
_FOLD_ACK_SEC = 15.0  # Hermes' busy ack after a folded message repeats the "💬 你补充" line
_FOLD_ACK_HEADS = ("↪", "⏩", "⚡")  # redirect / steer / interrupt acks, in every Hermes language
# the /stop reply ("⚡ 已停止。你可以继续此会话。"): the stopped card says it already. Hermes' chat-scope stop
# replies before any hook of ours runs, so it is recognised by its text (zh / en locales)
_STOP_ACK = re.compile(r"⚡\ufe0f?\s*(?:已停止|Stopped)")
_RECALL = re.compile(r"recalled (?:(\d+) memor(?:y|ies)|relevant memory)")  # Hermes writes this line in English
_RETRY = re.compile(  # Hermes writes its retry countdown in English whatever the display language
    r"(?:⏱️ (?P<why>Rate limited|Provider overloaded|The free model is busy)\.(?: Resets in (?P<reset>[^.]+)\.)?"
    r" Waiting|⏳ Retrying in) (?P<wait>[\d.]+)s \(attempt (?P<n>\d+)/(?P<m>\d+)\)"
)
_RETRY_WHY = {"Rate limited": "被限流", "Provider overloaded": "服务商过载", "The free model is busy": "免费模型繁忙"}
_RECOVERED = "♻️ Recovered reply"
_RECOVERED_REASONS = (
    ("gateway restarted", "网关重启时没确认送达 · 可能与上面重复"),
    ("reconnected", "平台重连后补发 · 可能与上面重复"),
    ("rate limit", "原消息被限流拒收 · 部分内容可能已在上面"),
)


def _notice_route(
    chat_id: str, reply_to: str | None, thread_id: str | None, reply_in_thread: bool, metadata: dict[str, Any] | None,
) -> ReplyRoute:
    metadata = metadata or {}
    return normalize_reply_route(
        chat_id, reply_to=reply_to, thread_id=thread_id or metadata.get("thread_id"),
        reply_in_thread=reply_in_thread or metadata.get("reply_in_thread") is True,
    )


def _closing(session: Session) -> bool:
    return session.finalizing or session.state.terminal


class NoticeRouter:
    def __init__(self, controller: Controller) -> None:
        self._ctrl = controller
        # ids handed back to Hermes for notices folded into a card -> (session, timeline entry or None)
        self._notice_ids: dict[str, tuple[Session, Entry | None]] = {}

    def _running_in(self, route: ReplyRoute) -> Session | None:
        """Resolve delayed busy notices by event id. Only unanchored notices may use chat/topic scope."""
        registry = self._ctrl._registry
        with registry.lock:
            if route.message_id is not None:
                # The registry also indexes anchor_id and folded events. A stale id must stay native.
                session = registry.sessions.get(route.message_id)
                if session is None or session.chat_id != route.chat_id:
                    return None
                if route.thread_id and session.reply_route.thread_id != route.thread_id:
                    return None
                if _closing(session):
                    return None
            else:
                if route.reply_in_thread and not route.thread_id:
                    return None  # no topic to scope the fallback
                running = {
                    s for s in registry.sessions.values()
                    if s.chat_id == route.chat_id and not _closing(s) and s.reply_route.thread_id == route.thread_id
                }
                if len(running) != 1:
                    return None
                session = running.pop()
            if session.state is State.PAUSED or session.message_id in registry.fallback:
                return None
        if session.guard is not None and session.guard.should_skip("hook"):
            return None
        return session

    async def on_outbound(
        self, *, chat_id: str, content: str, reply_to: str | None = None, thread_id: str | None = None,
        reply_in_thread: bool = False, metadata: dict[str, Any] | None = None,
    ) -> str | None:
        """Every plain message Hermes sends to a Feishu chat: a recovered reply becomes a card, a short notice
        a line in the running card; ``None`` lets the adapter send it itself."""
        if (metadata or {}).get("notify"):
            return None
        if isinstance(content, str) and content.startswith(_RECOVERED):
            return await self._recovered_card(
                chat_id, content, reply_to=reply_to, thread_id=thread_id,
                reply_in_thread=reply_in_thread, metadata=metadata,
            )
        return self.on_outbound_text(
            chat_id=chat_id, content=content, reply_to=reply_to, thread_id=thread_id,
            reply_in_thread=reply_in_thread, metadata=metadata,
        )

    async def _recovered_card(
        self, chat_id: str, content: str, *, reply_to: str | None = None, thread_id: str | None = None,
        reply_in_thread: bool = False, metadata: dict[str, Any] | None = None,
    ) -> str | None:
        try:
            route = _notice_route(chat_id, reply_to, thread_id, reply_in_thread, metadata)
            if not self._ctrl.enabled or (route.thread_id and route.message_id is None):
                return None
            head, _, body = content.partition("\n\n")
            reason = next((zh for key, zh in _RECOVERED_REASONS if key in head), "补发 · 可能与上面重复")
            client = await self._ctrl._client_for(chat_id)
            card = render_recovered(body or content, reason)
        except Exception:
            _logger.warning("recovered card preparation failed: chat=%s", chat_id[:12], exc_info=True)
            return None
        try:
            if route.reply_in_thread:
                message_id = await client.send_card(chat_id, card, reply_to=route.message_id, reply_in_thread=True)
            else:
                message_id = await client.send_card(chat_id, card, reply_to=route.message_id)
            if not message_id:
                raise RuntimeError("recovered reply card returned no message_id")
        except Exception as exc:
            if classify_delivery_failure(exc).value == "unknown":
                _logger.warning("recovered card outcome unknown; suppressing native replay: chat=%s", chat_id[:12])
                return f"lark-recovered-unknown-{uuid.uuid4().hex[:16]}"
            _logger.warning("recovered reply card failed, Hermes sends text: chat=%s", chat_id[:12], exc_info=True)
            return None
        metrics.increment("notice.recovered_card")
        return message_id

    def on_outbound_text(
        self, *, chat_id: str, content: str, reply_to: str | None = None, thread_id: str | None = None,
        reply_in_thread: bool = False, metadata: dict[str, Any] | None = None,
    ) -> str | None:
        """Hermes is about to post a plain message into a chat whose card is running (a busy ack, the
        memory-recall line, a process receipt, a credits notice). Keep it in the card as a grey line and
        hand back an id for later edits; ``None`` lets the message go out as usual."""
        if (metadata or {}).get("notify"):
            return None  # Feishu owns formal notifications, even short replies.
        if not self._ctrl.enabled or not chat_id or not isinstance(content, str):
            return None
        text = content.strip()
        if not text or len(text) > _NOTICE_MAX_CHARS or text.count("\n") >= _NOTICE_MAX_LINES:
            return None
        route = _notice_route(chat_id, reply_to, thread_id, reply_in_thread, metadata)
        session = self._running_in(route)
        if session is None:
            return None
        note_id = f"lark-notice-{uuid.uuid4().hex[:16]}"
        if self._redundant_ack(session, text, route.message_id):
            metrics.increment("notice.ack_dropped")
            self._remember_notice(note_id, session, None)
            return note_id  # the "💬 你补充" line already says it
        retry = _RETRY.search(text)
        if retry is not None:
            return self._retry_line(session, retry, note_id)
        recall = _RECALL.search(text)
        if recall is not None:
            session.memories = (session.memories or 0) + int(recall.group(1) or 0)  # a footer chip, not a line
            self._remember_notice(note_id, session, None)
            self._ctrl._wake(session)
            return note_id
        with session.lock:
            entry = session.add_notice(text)
        self._remember_notice(note_id, session, entry)
        session.touched = time.monotonic()
        self._ctrl._wake(session)
        metrics.increment("notice.folded")
        return note_id

    def _retry_line(self, session: Session, retry: re.Match[str], note_id: str) -> str:
        """One line for a whole retry countdown, in Chinese, rewritten while nothing else came after it."""
        parts = [f"⏱️ {_RETRY_WHY.get(retry['why'] or '', '重试中')}", f"第 {retry['n']}/{retry['m']} 次重试",
                 f"等 {retry['wait']}s"]
        if retry["reset"]:
            parts.append(f"{retry['reset'].strip().lstrip('~')} 后重置")
        line = " · ".join(parts)
        with session.lock:
            entry = session.retry_entry
            if entry is not None and session.timeline and session.timeline[-1] is entry:
                entry.text = line
            else:
                entry = session.add_notice(line)
                session.retry_entry = entry
        self._remember_notice(note_id, session, entry)
        self._ctrl._wake(session)
        return note_id

    def _remember_notice(self, note_id: str, session: Session, entry: Entry | None) -> None:
        self._notice_ids[note_id] = (session, entry)
        while len(self._notice_ids) > _NOTICE_IDS_MAX:
            del self._notice_ids[next(iter(self._notice_ids))]

    @staticmethod
    def _redundant_ack(session: Session, text: str, reply_to: str | None) -> bool:
        if not text.startswith(_FOLD_ACK_HEADS):
            return False
        if session.stopping or _STOP_ACK.match(text):
            session.stopping = True
            return True
        folded = {*session.aliases} - {session.message_id}
        return bool(reply_to and reply_to in folded) or time.monotonic() - session.folded_at < _FOLD_ACK_SEC

    def on_outbound_edit(self, *, message_id: str, content: str) -> bool:
        """Hermes edits a notice it believes it sent: rewrite the line (a finished card keeps its text)."""
        found = self._notice_ids.get(message_id) if isinstance(message_id, str) else None
        if found is None:
            return False
        session, entry = found
        if entry is not None and not _closing(session) and isinstance(content, str) and content.strip():
            with session.lock:
                entry.text = content.strip()[:_NOTICE_MAX_CHARS]
            self._ctrl._wake(session)
        return True

    def on_outbound_delete(self, *, message_id: str) -> bool:
        """Hermes cleans up a notice (progress bubbles at the end of a turn): drop the line while it runs."""
        found = self._notice_ids.pop(message_id, None) if isinstance(message_id, str) else None
        if found is None:
            return False
        session, entry = found
        if entry is not None and not _closing(session):
            with session.lock:
                entry.text = ""
            self._ctrl._wake(session)
        return True

    # ------------------------------------------------------------------ background review

    def defer_background_review(self, *, message_id: str, text: str, sender: Callable[[str], Any]) -> bool:
        if not self._ctrl.enabled or not text or not callable(sender):
            return False
        session = self._ctrl._active(message_id)
        if session is None:
            return False
        with session.reviews_lock:
            if session.reviews_closed:
                return False
            session.reviews.append((text, sender))
        return True

    @staticmethod
    def close_reviews(session: Session, *, embed: bool) -> None:
        with session.reviews_lock:
            session.reviews_closed = True
            pending = list(session.reviews)
        if embed:
            session.notices.extend(text.strip() for text, _ in pending if text.strip())

    @staticmethod
    def flush_reviews(session: Session, delivered: bool, *, only_unclosed: bool = False) -> None:
        """Embedded in a delivered card: drop the senders. Otherwise let Hermes send them natively."""
        with session.reviews_lock:
            if only_unclosed and session.reviews_closed:
                return
            session.reviews_closed = True
            pending, session.reviews = list(session.reviews), []
        if delivered:
            return
        for text, sender in pending:
            try:
                sender(text)
            except Exception:
                _logger.debug("background review sender failed", exc_info=True)

    # ------------------------------------------------------------------ static deliveries

    def on_cron_deliver(
        self, *, chat_id: str, content: str, loop: asyncio.AbstractEventLoop | None, task_name: str = "",
        run_time: str = "", job_id: str = "", media_files: object = None, execution_id: str = "",
        force_document: bool = False,
    ) -> dict[str, object] | bool:
        if (force_document and media_files) or not self._ctrl.enabled or not content or not chat_id:
            return False
        coro = self._ctrl.static.cron(
            chat_id, content, task_name=task_name, run_time=run_time, job_id=job_id,
            media_files=media_files, text_size=self._ctrl.source.settings().text_size, execution_id=execution_id,
        )
        try:
            if loop is not None and loop.is_running() and not loop.is_closed():
                try:
                    future = asyncio.run_coroutine_threadsafe(coro, loop)
                except Exception:
                    coro.close()
                    raise
                message_id = future.result(timeout=30)
            else:
                message_id = asyncio.run(coro)
            if not message_id:
                raise RuntimeError("cron card send returned no message_id")
            return {"success": True, "message_id": str(message_id), "raw_response": {"delivery": "feishu_card"}}
        except (CronDeliveryOutcomeUnknown, DeliveryLedgerError, TimeoutError):
            _logger.warning("cron card outcome unknown; suppressing native replay", exc_info=True)
            return {"success": False, "delivery_outcome": "unknown"}
        except FeishuAPIError as exc:
            _logger.warning("cron card delivery failed: code=%s", exc.code, exc_info=True)
            if classify_delivery_failure(exc).value == "unknown":
                return {"success": False, "delivery_outcome": "unknown"}
            return False
        except Exception:
            _logger.warning("cron card delivery failed", exc_info=True)
            return False

    async def on_background_deliver(
        self, *, chat_id: str, preview: str, content: str, reply_to_message_id: str | None = None,
        thread_id: str | None = None, reply_in_thread: bool = False, metadata: dict[str, Any] | None = None,
    ) -> bool:
        try:
            if not content or not chat_id or not self._ctrl.enabled:
                return False
            route = _notice_route(chat_id, reply_to_message_id, thread_id, reply_in_thread, metadata)
            if route.thread_id and route.message_id is None:
                return False
            text_size = self._ctrl.source.settings().text_size
            client = await self._ctrl._client_for(chat_id)
            card = render_background(preview, content, text_size=text_size)
        except Exception:
            _logger.warning("background card preparation failed: chat=%s", chat_id[:12], exc_info=True)
            return False
        try:
            if route.reply_in_thread:
                await client.send_card(chat_id, card, reply_to=route.message_id, reply_in_thread=True)
            else:
                await client.send_card(chat_id, card, reply_to=route.message_id)
            return True
        except Exception as exc:
            if classify_delivery_failure(exc).value == "unknown":
                _logger.warning("background card outcome unknown; suppressing native replay: chat=%s", chat_id[:12])
                return True
            _logger.warning("background card delivery failed", exc_info=True)
            return False
