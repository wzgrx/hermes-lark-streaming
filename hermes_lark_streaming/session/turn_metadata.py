"""Turn content, retry routes, footer telemetry, and failure summaries."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from ..card.model import Footer
from ..details.pool import Bench
from ..details.sections.usage import error_kind
from ..metrics import metrics
from ..transport.reply_route import ReplyRoute
from .state import Session
from .text import split_reasoning_text, strip_reasoning_tags

if TYPE_CHECKING:
    from .controller import Controller

_logger = logging.getLogger("hermes_lark_streaming")


def _int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _provider(session: Session) -> str:
    if session.telemetry is None:
        return ""
    value = session.telemetry.snapshot().get("provider")
    return value if isinstance(value, str) else ""


def _footer_for(self: Controller, session: Session, model: str, context: dict[str, Any] | None) -> Footer:
    """Telemetry wins; Hermes' result payload only fills what telemetry never saw."""
    footer = session.telemetry.footer() if session.telemetry is not None else Footer()
    used = footer.context_used
    cap = footer.context_max
    if context:
        used = used if used is not None else _int(context.get("used_tokens"))
        cap = cap or _int(context.get("max_tokens"))
    return Footer(
        model=footer.model or model, context_used=used, context_max=cap, cache_hit=footer.cache_hit,
        cache_hit_is_floor=footer.cache_hit_is_floor, partial=footer.partial,
        route=self._route_with_keys(footer.route, session), reasoning=footer.reasoning,
        memories=session.memories,
    )


def _line_states(self: Controller) -> list[tuple[str, Bench | None]]:
    """Every subscription key in serving order (the Go pool, then the fallback's), with its cooldown."""
    from .controller import pool_status

    rows = [r for r in self.details_config.account_settings().get("accounts") or [] if isinstance(r, dict)]
    return [*pool_status(self.home, "opencode-go", rows), *pool_status(self.home, "opendesign", rows)]


def _when(self: Controller, until: float) -> str:
    from .controller import time

    moment = datetime.fromtimestamp(until, ZoneInfo(self.details_config.zone))
    return moment.strftime("%H:%M" if until - time.time() < 86400 else "%m-%d %H:%M")


def _failure_summary(self: Controller, session: Session) -> str:
    """``暂时没有可用线路 · Go 221 被限流 · Go a22 额度用完 10-20 14:26 恢复`` when every key is cooling
    down; otherwise what kind of error ended the turn."""
    lines = self._line_states()
    benched = [(label, info) for label, info in lines if info is not None]
    parts = []
    for label, (until, quota) in benched:
        state = "额度用完" if quota else "被限流"
        parts.append(f"{label} {state}" + (f" {self._when(until)} 恢复" if until is not None else ""))
    if lines and len(benched) == len(lines):
        return " · ".join(["暂时没有可用线路", *parts])
    data = session.telemetry.snapshot() if session.telemetry is not None else {}
    kind = error_kind(str((data or {}).get("last_error_type") or ""))
    return " · ".join(["本轮出错", *([kind] if kind else []), *parts])


def _note_route_switch(self: Controller, session: Session) -> None:
    """A request went to another subscription than the one before: say so in the timeline, with when the
    exhausted key comes back (worker thread; reads the pool state Hermes persisted for the rotation)."""
    from .controller import _POOLED, bench_info, time

    route = self._route_with_keys(session.telemetry.footer().route, session)
    tail = route.split(" → ")[-1] if route else ""
    if not tail or tail == session.route_tail:
        return
    old, session.route_tail = session.route_tail, tail
    if not old:
        return
    rows = [r for r in self.details_config.account_settings().get("accounts") or [] if isinstance(r, dict)]
    info = next((i for p in _POOLED if (i := bench_info(self.home, p, old, rows)) is not None), None)
    why = ""
    if info is not None:
        until, quota = info
        why = f" · {old} {'额度用完' if quota else '被限流'}"
        if until is not None:
            moment = datetime.fromtimestamp(until, ZoneInfo(self.details_config.zone))
            why += f" · {moment.strftime('%H:%M' if until - time.time() < 86400 else '%m-%d %H:%M')} 恢复"
    with session.lock:
        session.add_note(f"{old} → {tail}{why}", label="🔀 换线路")
    _logger.info("route switched: msg=%s %s -> %s", session.message_id[:12], old, tail)


def _route_with_keys(self: Controller, route: str, session: Session) -> str:
    """Name the subscription key behind a pooled provider ("Go" → "Go a22 → Go 221")."""
    from .controller import _POOLED, pool_route, time

    if not route:
        return route
    since = session.telemetry.created_at if session.telemetry is not None else time.time()
    rows = [r for r in self.details_config.account_settings().get("accounts") or [] if isinstance(r, dict)]
    parts = route.split(" → ")
    for provider, short in _POOLED.items():
        if short in parts:
            keys = pool_route(self.home, provider, since, rows)
            if keys:
                i = len(parts) - 1 - parts[::-1].index(short)  # the newest use of the provider
                parts[i:i + 1] = keys
    return " → ".join(parts)[:60]


def retry_prompt(
    self: Controller, *, turn: str, chat_id: str, click_id: str,
    thread_id: str | None = None, reply_in_thread: bool = False,
) -> str | None:
    """The text to send again for a retry click on ``turn``'s card: ``None`` when the turn is unknown here
    (Hermes' own /retry then), ``""`` for a repeat click inside the guard window (ignore it)."""
    from .controller import _PROMPTS_MAX, _RETRY_GUARD_SEC, time

    found = self._prompts.get(turn)
    if found is None or found[0].chat_id != chat_id:
        return None
    route, text = found
    if thread_id and route.thread_id and thread_id != route.thread_id:
        return None
    now = time.monotonic()
    if now - self._retried.get(turn, -_RETRY_GUARD_SEC) < _RETRY_GUARD_SEC:
        return ""
    self._retried[turn] = now
    while len(self._retried) > _PROMPTS_MAX:
        del self._retried[next(iter(self._retried))]
    if click_id:
        self._retry_anchor[click_id] = ReplyRoute(
            chat_id, route.thread_id or thread_id, route.message_id, route.reply_in_thread or reply_in_thread,
        )
        while len(self._retry_anchor) > _PROMPTS_MAX:
            del self._retry_anchor[next(iter(self._retry_anchor))]
    metrics.increment("card.retry")
    return text


def on_turn_folded(
    self: Controller, *, message_id: str | None, new_message_id: str | None, anchor_id: str | None = None,
    text: str = "", session_key: str | None = None,
) -> bool:
    """Hermes folded a message sent mid-turn into the running turn (steer, or interrupt-mode redirect).

    A redirect re-anchors the turn: from here on its deltas, follow-up boundary and completion carry
    the *new* message id. Without this alias every later update was refused as an unknown session, the
    card froze and Hermes delivered the rest as plain text.
    """
    if not self.enabled:
        return False
    session = self._registry.bind_aliases(message_id, session_key, new_message_id, anchor_id)
    if session is None:
        return False
    if text.strip():
        with session.lock:
            session.add_note(text.strip())
        self._wake(session)
    _logger.info("turn folded: msg=%s new=%s", session.message_id[:12], (new_message_id or "")[:12])
    return True


def on_thinking(self: Controller, *, message_id: str, text: str) -> bool:
    if not self.enabled or not text or (session := self._live(message_id)) is None:
        return False
    parts = split_reasoning_text(text)
    reasoning, answer = parts.get("reasoning_text"), parts.get("answer_text")
    show = bool(reasoning) and self.source.show_reasoning
    if not show and not answer:
        return False
    with session.lock:
        if show:
            session.add_thought(reasoning or "")
        if answer:
            session.add_answer(answer)
    self._wake(session)
    return True


def on_reasoning(self: Controller, *, message_id: str, text: str) -> bool:
    if not self.enabled or not self.source.show_reasoning or (session := self._active(message_id)) is None:
        return False
    with session.lock:
        session.add_thought(text)
    self._wake(session)
    return True


def on_answer(self: Controller, *, message_id: str, text: str) -> bool:
    if not self.enabled or not text or (session := self._live(message_id)) is None:
        return False
    with session.lock:
        session.raw_answer.append(text)  # MEDIA: directives are scanned from the raw deltas
        answer = strip_reasoning_tags(text)
        if not answer:
            return False
        session.add_answer(answer)
    self._wake(session)
    return True
