"""Runtime bridge called by the code injected into Hermes (see ``snippets``).

Every function is exception-safe (never raises into Hermes) and forwards to the session controller, fetched
lazily so importing this module never pulls in the session or transport layers.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any, Concatenate, ParamSpec, TypedDict, TypeVar, Unpack

from ..card.model import TodoItem
from ..card.redact import redact
from .tool_result import normalize_tool_completion

_logger = logging.getLogger("hermes_lark_streaming")
P = ParamSpec("P")
R = TypeVar("R")


class _ThreadOptions(TypedDict, total=False):
    thread_id: str | None
    reply_in_thread: bool


class _DeliveryOptions(_ThreadOptions, total=False):
    metadata: dict[str, Any] | None


class _CompletionFlags(TypedDict, total=False):
    partial: bool
    answer_kept: bool | None
    answer_text: str | None
    runtime_reply: bool
    error: Any
    output_capped: bool
    outcome_out: dict[str, Any]


def _supported_kwargs(method: Callable[..., Any], **kwargs: Any) -> dict[str, Any]:
    """Filter before the call. Retrying a TypeError could send the same card twice."""
    try:
        params = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return kwargs
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {key: value for key, value in kwargs.items() if key in params}


def _controller() -> Any | None:
    """The active controller, or None when streaming is disabled."""
    from hermes_lark_streaming.session import get_controller  # type: ignore[attr-defined,unused-ignore]

    ctrl = get_controller()
    return ctrl if ctrl is not None and getattr(ctrl, "enabled", True) else None


def _safe(default: R, level: int = logging.WARNING) -> Callable[[Callable[Concatenate[Any, P], R]], Callable[P, R]]:
    def decorator(func: Callable[Concatenate[Any, P], R]) -> Callable[P, R]:
        @wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            try:
                ctrl = _controller()
                return default if ctrl is None else func(ctrl, *args, **kwargs)
            except Exception as exc:
                _logger.log(level, "%s error: %s", func.__name__, exc, exc_info=True)
                return default

        return wrapper

    return decorator


def _safe_async(
    default: R, level: int = logging.WARNING
) -> Callable[[Callable[Concatenate[Any, P], Awaitable[R]]], Callable[P, Awaitable[R]]]:
    def decorator(func: Callable[Concatenate[Any, P], Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        @wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            try:
                ctrl = _controller()
                return default if ctrl is None else await func(ctrl, *args, **kwargs)
            except Exception as exc:
                _logger.log(level, "%s error: %s", func.__name__, exc, exc_info=True)
                return default

        return wrapper

    return decorator


STOP_ACTION = "stop"
RETRY_ACTION = "retry"
STOP_JOB_ACTION = "stopjob"
TODO_TOOLS = frozenset({"todo_list", "todo"})  # Hermes registers todo_list; older builds used todo
_CARD_CLICK = "/card button "


def card_value(text: Any) -> dict[str, Any] | None:
    """The value of our button in a card click that Hermes' Feishu adapter turned into ``/card button {value}``."""
    if not isinstance(text, str) or not text.startswith(_CARD_CLICK):
        return None
    try:
        value = json.loads(text[len(_CARD_CLICK):])
    except ValueError:
        return None
    return value if isinstance(value, dict) and isinstance(value.get("lark_card"), str) else None


def card_button(text: Any) -> str | None:
    value = card_value(text)
    return str(value["lark_card"]) if value is not None else None


def parse_todos(result: Any) -> list[TodoItem] | None:
    """The task list in a todo tool result (``{"todos": [{id, content, status, parent?}], ...}``)."""
    try:
        data = json.loads(result) if isinstance(result, str) else result
    except ValueError:
        return None
    rows = data.get("todos") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return None
    items = []
    for row in rows[:50]:
        if isinstance(row, dict) and isinstance(row.get("content"), str):
            status = str(row.get("status") or "pending").lower()
            items.append(TodoItem(redact(row["content"])[:200], status, bool(row.get("parent"))))
    return items


def _mid(ctrl: Any, message_id: str | None, session_key: str | None) -> str | None:
    """The card a hook belongs to: its message id, or for a Hermes-generated turn (no message) its session's."""
    return message_id or ctrl.synthetic_id_for(session_key)


def _raw_message(event: Any) -> Any:
    raw = getattr(event, "raw_message", None)
    raw_event = raw.get("event") if isinstance(raw, dict) else getattr(raw, "event", None)
    message = None
    if isinstance(raw_event, dict):
        message = raw_event.get("message")
    elif raw_event is not None:
        message = getattr(raw_event, "message", None)
    if message is None and isinstance(raw, dict):
        message = raw.get("message")
    return raw if message is None else message


def _retry_click(ctrl: Any, event: Any, chat: str, turn: str) -> bool:
    """Send the turn's own message again as a new message (a fresh card replying to it); a repeat click
    within the guard window is ignored. Unknown turns (a restart lost them) fall back to Hermes' /retry."""
    outcome = ctrl.retry_prompt(turn=turn, chat_id=chat, click_id=str(getattr(event, "message_id", "") or ""))
    if outcome == "":
        _logger.info("card retry button repeated: chat=%s turn=%s", chat[:12], turn[:12])
        return True  # a repeat click inside the guard window: drop it
    if outcome is None:
        event.text = "/retry"
    else:
        event.text = outcome
        kind: Any = type(getattr(event, "message_type", None))
        with contextlib.suppress(AttributeError, KeyError, TypeError):
            event.message_type = kind["TEXT"]  # a plain message again, not a slash command (Hermes' enum)
    _logger.info("card retry button: chat=%s turn=%s known=%s", chat[:12], turn[:12], outcome is not None)
    return False


@_safe(False)
def on_feishu_normalize(
    ctrl: Any, *, message_id: str, source: Any, event: Any, reply_anchor_id: str | None = None
) -> bool:
    """Clear the false ``thread_id`` Hermes' Feishu adapter sets on quoted messages (absent in the raw event), and
    route our card buttons before Hermes sees the click. ``True``: handled here, Hermes drops the event."""
    if getattr(getattr(source, "platform", None), "value", "") != "feishu":
        return False
    value = card_value(getattr(event, "text", None))
    action = value.get("lark_card") if value is not None else None
    chat = str(getattr(source, "chat_id", ""))
    if action == STOP_ACTION:
        event.text = "/stop"  # Hermes delivers card clicks as "/card button {value}"; /stop reaches a busy session
        _logger.info("card stop button: chat=%s", chat[:12])
        return False
    if action == RETRY_ACTION and value is not None:
        return _retry_click(ctrl, event, chat, str(value.get("turn") or ""))
    if action == STOP_JOB_ACTION and value is not None:
        ctrl.stop_job(job_id=str(value.get("job") or ""), chat_id=chat)
        _logger.info("card stop-job button: chat=%s job=%s", chat[:12], str(value.get("job") or "")[:10])
        return True  # handled here: Hermes would answer an unknown /card command
    message = _raw_message(event)
    real_thread = message.get("thread_id") if isinstance(message, dict) else getattr(message, "thread_id", None)
    reply_to = getattr(event, "reply_to_message_id", None)
    source_thread = getattr(source, "thread_id", None)
    _logger.info(
        "feishu inbound ids: msg=%s anchor=%s source_thread=%s raw_thread=%s reply_to=%s",
        message_id,
        reply_anchor_id,
        source_thread,
        real_thread,
        reply_to,
    )
    if reply_to and source_thread and not real_thread and not str(source_thread).startswith("omt_"):
        source.thread_id = None
        event.source = source
    return False


@_safe(False)
def on_turn_folded(
    ctrl: Any,
    *,
    message_id: str | None,
    new_message_id: str | None,
    anchor_id: str | None = None,
    text: str = "",
    session_key: str | None = None,
) -> bool:
    """A message sent while the turn ran was folded into it (Hermes steer / interrupt-mode redirect)."""
    return bool(ctrl.on_turn_folded(
        message_id=message_id, new_message_id=new_message_id, anchor_id=anchor_id, text=text,
        session_key=session_key,
    ))


_NO_NOTICE: str | None = None


@_safe_async(_NO_NOTICE)
async def on_outbound_text(
    ctrl: Any, *, chat_id: str, content: str, reply_to: str | None = None, **route: Unpack[_DeliveryOptions]
) -> str | None:
    """Feishu adapter ``send``: an id when the text was taken over (a line in the running card, or a recovered
    reply sent as a card), so the adapter skips its own send."""
    taken = await ctrl.on_outbound(chat_id=chat_id, content=content, reply_to=reply_to, **route)
    return taken if isinstance(taken, str) else None


@_safe(False)
def on_outbound_edit(ctrl: Any, *, message_id: str, content: str) -> bool:
    return bool(ctrl.on_outbound_edit(message_id=message_id, content=content))


@_safe(False)
def on_outbound_delete(ctrl: Any, *, message_id: str) -> bool:
    return bool(ctrl.on_outbound_delete(message_id=message_id))


@_safe(None)
def on_message_started(
    ctrl: Any,
    *,
    message_id: str,
    chat_id: str,
    anchor_id: str | None = None,
    session_key: str | None = None,
    text: str = "",
    **route: Unpack[_ThreadOptions],
) -> None:
    ctrl.on_message_started(
        message_id=message_id, chat_id=chat_id, anchor_id=anchor_id, session_key=session_key, text=text, **route,
    )


async def _finish_card(
    ctrl: Any, *, answer: str, is_error: bool, completed: bool | None = True,
    partial: bool = False, answer_kept: bool | None = None, answer_text: str | None = None,
    runtime_reply: bool = False, error: Any = None, output_capped: bool = False,
    outcome_out: dict[str, Any] | None = None, **kwargs: Any,
) -> bool:
    # The runner projects an explicit answer_kept=False as runtime_reply.
    if answer_kept is None:
        text = (answer_text or answer or "").strip()
        answer_kept = bool(text and not runtime_reply and text != str(error or "").strip()
                           and (answer_text or partial or not is_error))
    options = _supported_kwargs(
        ctrl.on_completed_wait, **kwargs, answer=answer, is_error=is_error or bool(error),
        partial=partial, answer_kept=answer_kept, completed=completed is not False,
        answer_text=answer_text, runtime_reply=runtime_reply, error=error, output_capped=output_capped,
        outcome_out=outcome_out if outcome_out is not None else {},
    )
    if "answer_text" not in options and answer_kept and answer_text and "answer" in options:
        options["answer"] = answer_text
    return bool(await ctrl.on_completed_wait(**options))


@_safe_async(False)
async def on_message_completed_wait(
    ctrl: Any,
    *,
    message_id: str,
    answer: str = "",
    is_error: bool = False,
    duration: float = 0.0,
    model: str = "",
    tokens: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    deliver_all_media: bool = False,
    session_key: str | None = None,
    silent: bool = False,
    completed: bool | None = True,
    **flags: Unpack[_CompletionFlags],
) -> bool:
    """Await card finalisation; True means the card carries the answer and Hermes must not resend it."""
    mid = _mid(ctrl, message_id, session_key)
    if silent:
        if mid:
            ctrl.on_aborted(message_id=mid)
        return False
    return await _finish_card(
        ctrl, message_id=mid, answer=answer, is_error=is_error, duration=duration, model=model,
        tokens=tokens, context=context, deliver_all_media=deliver_all_media, completed=completed, **flags,
    )


@_safe(False)
def on_message_needs_text_fallback(ctrl: Any, *, message_id: str, session_key: str | None = None) -> bool:
    """True once when CardKit failed and the gateway must send plain text."""
    if not message_id and session_key:
        # Completion already dropped the live synthetic id.
        return bool(ctrl.consume_synthetic_fallback(session_key))
    return bool(message_id and ctrl.consume_text_fallback(message_id))


def _legacy_media_directives(result: dict[str, Any], raw: dict[str, Any]) -> str:
    """Keep directives from either reply without replaying prose or fenced examples."""
    from ..transport.media import _directive_spans

    directives: dict[str, None] = {}
    for source in (result, raw):
        text = source.get("final_response")
        if isinstance(text, str):
            for start, end in _directive_spans(text):
                directives[text[start:end]] = None
    return "\n".join(directives)


@_safe_async(False)
async def on_queued_followup_boundary(
    ctrl: Any, *, message_id: str | None, result: dict[str, Any], interrupted: bool | None = None,
    answer: str | None = None, silent: bool = False,
    session_key: str | None = None, raw_result: dict[str, Any] | None = None,
    outcome_out: dict[str, Any] | None = None,
) -> bool:
    """Complete the current card before Hermes drains a queued follow-up turn.

    Hermes decides on the raw result while its delivery result can be a separate dict, so follow the core's
    interrupt decision rather than the normalised dict's flag.
    """
    mid = _mid(ctrl, message_id, session_key)
    if silent:
        if mid:
            ctrl.on_aborted(message_id=mid)
        return False
    if not isinstance(result, dict) or (bool(result.get("interrupted")) if interrupted is None else interrupted):
        return False
    raw = raw_result if isinstance(raw_result, dict) else {}
    outcome = outcome_out if outcome_out is not None else {}
    error = result.get("error") or raw.get("error")
    failed = bool(result.get("failed") or raw.get("failed"))
    sent = await _finish_card(
        ctrl, message_id=mid, answer=answer if answer is not None else result.get("final_response") or "",
        is_error=failed, duration=0.0, model=result.get("model", ""),
        tokens={"input_tokens": result.get("input_tokens", 0), "output_tokens": result.get("output_tokens", 0)},
        context={"used_tokens": result.get("last_prompt_tokens", 0), "max_tokens": result.get("context_length", 0)},
        partial=bool(result.get("partial") or raw.get("partial")),
        answer_kept=result.get("answer_kept", raw.get("answer_kept")),
        completed=result.get("completed", raw.get("completed")) is not False,
        answer_text=result.get("answer_text") or raw.get("answer_text"),
        runtime_reply=bool(result.get("runtime_reply") or raw.get("runtime_reply")),
        output_capped=bool(result.get("output_capped") or raw.get("output_capped")),
        error=error, outcome_out=outcome, deliver_all_media=not failed,
    )
    if sent:
        result["response_previewed"] = True
        result["already_sent"] = True
        result["media_already_delivered"] = not failed and outcome.get("media_delivered") is True
        if answer is None:  # Legacy Core scans final_response and would resend any remaining prose.
            result["final_response"] = (
                "" if result["media_already_delivered"] else _legacy_media_directives(result, raw)
            )
    elif mid:
        ctrl.consume_text_fallback(mid)
    elif session_key:
        ctrl.consume_synthetic_fallback(session_key)
    return sent


@_safe(None)
def on_queued_followup_result(ctrl: Any, *, message_id: str, followup_result: dict[str, Any]) -> None:
    """Carry the deepest queued follow-up id back to the outer completion hook."""
    if isinstance(followup_result, dict) and message_id:
        followup_result.setdefault("_hermes_lark_completion_id", message_id)


@_safe(False)
def on_tool_updated(
    ctrl: Any,
    *,
    message_id: str,
    tool_name: str,
    status: str,
    detail: str = "",
    result: Any = None,
    is_error: Any = None,
    session_key: str | None = None,
    command: str = "",
) -> bool:
    mid = _mid(ctrl, message_id, session_key)
    if mid and tool_name in TODO_TOOLS and status == "completed" and (todos := parse_todos(result)) is not None:
        ctrl.on_todos(message_id=mid, todos=todos)
    status, detail = normalize_tool_completion(tool_name, status, detail, result=result, is_error=is_error)
    return bool(mid) and bool(ctrl.on_tool_update(message_id=mid, tool_name=tool_name, status=status, detail=detail,
                                                  command=command))


_SUBAGENT_DETAIL_KEYS = (
    "subagent_id", "task_index", "task_count", "goal", "delegation_id", "tool_count", "status", "duration_seconds",
    "summary", "failure_reason",
)


@_safe(False, logging.DEBUG)
def on_subagent_event(
    ctrl: Any,
    *,
    message_id: str | None,
    event_type: str,
    tool_name: str = "",
    preview: str = "",
    details: Any = None,
    session_key: str | None = None,
) -> bool:
    """A delegated child's progress relayed to the parent turn's tool callback; True = shown on the card."""
    mid = _mid(ctrl, message_id, session_key)
    raw = details if isinstance(details, dict) else {}
    picked = {k: raw[k] for k in _SUBAGENT_DETAIL_KEYS if k in raw}  # scalars only; no file lists or tails
    return bool(mid) and bool(ctrl.on_subagent_event(
        message_id=mid, event_type=event_type, tool_name=tool_name, preview=preview, details=picked,
    ))


@_safe(False, logging.DEBUG)
def on_answer_delta(ctrl: Any, *, message_id: str, text: str, session_key: str | None = None) -> bool:
    mid = _mid(ctrl, message_id, session_key)
    return bool(mid) and bool(ctrl.on_answer(message_id=mid, text=text))


@_safe(False, logging.DEBUG)
def on_thinking_delta(ctrl: Any, *, message_id: str, text: str, session_key: str | None = None) -> bool:
    mid = _mid(ctrl, message_id, session_key)
    return bool(mid) and bool(ctrl.on_thinking(message_id=mid, text=text))


@_safe(False, logging.DEBUG)
def on_reasoning_delta(ctrl: Any, *, message_id: str, text: str, session_key: str | None = None) -> bool:
    mid = _mid(ctrl, message_id, session_key)
    return bool(mid) and bool(ctrl.on_reasoning(message_id=mid, text=text))


@_safe(False, logging.DEBUG)
def on_background_review_message(ctrl: Any, *, message_id: str, text: str, sender: Callable[[str], Any]) -> bool:
    return bool(ctrl.defer_background_review(message_id=message_id, text=text, sender=sender))


@_safe(None)
def on_message_aborted(ctrl: Any, *, message_id: str, session_key: str | None = None) -> None:
    mid = _mid(ctrl, message_id, session_key)
    if mid:
        ctrl.on_aborted(message_id=mid)


@_safe_async(False)
async def on_session_aborted(ctrl: Any, *, session_key: str) -> bool:
    """Terminate the active card after Hermes handles a busy-session /stop."""
    return bool(await ctrl.on_session_aborted(session_key=session_key))


@_safe(None)
def on_message_interrupted(
    ctrl: Any,
    *,
    message_id: str,
    new_message_id: str,
    chat_id: str,
    anchor_id: str | None = None,
    session_key: str | None = None,
    **route: Unpack[_ThreadOptions],
) -> None:
    ctrl.on_interrupted(
        old_message_id=message_id,
        new_message_id=new_message_id,
        chat_id=chat_id,
        anchor_id=anchor_id,
        session_key=session_key,
        **route,
    )


_NO_RECEIPT: dict[str, object] | bool = False


@_safe(_NO_RECEIPT)
def on_cron_deliver(
    ctrl: Any,
    *,
    chat_id: str,
    content: str,
    loop: Any = None,
    task_name: str = "",
    run_time: str = "",
    job_id: str = "",
    media_files: object = None,
    execution_id: str = "",
    force_document: bool = False,
    for_failure: bool = False,
    last_run_at: str | float | None = None,
    started_at: str | float | None = None,
) -> dict[str, object] | bool:
    """Send a cron result as a card; returns a receipt dict (with ``message_id``) on verified delivery.

    ``media_files`` (``[(path, is_voice), ...]``) is forwarded because Hermes strips MEDIA tags before this
    hook and skips its own attachment delivery when the hook returns truthy.
    """
    run_time = run_time or str(started_at or last_run_at or "")
    options = _supported_kwargs(
        ctrl.on_cron_deliver, chat_id=chat_id, content=content, loop=loop, task_name=task_name,
        run_time=run_time, job_id=job_id, media_files=media_files, execution_id=execution_id,
        for_failure=for_failure, last_run_at=last_run_at, started_at=started_at,
        **({"force_document": True} if force_document else {}),
    )
    if for_failure and "for_failure" not in options:
        # Older controllers key solely on execution_id or (job_id, run_time).
        if execution_id and "execution_id" in options:
            options["execution_id"] = execution_id + ":failure"
        elif job_id and run_time and "job_id" in options:
            options["job_id"] = job_id + ":failure"
    result: dict[str, object] | bool = ctrl.on_cron_deliver(**options)
    return result


@_safe_async(False)
async def on_background_deliver(
    ctrl: Any, *, chat_id: str, preview: str, content: str, reply_to_message_id: str | None = None,
    **route: Unpack[_DeliveryOptions],
) -> bool:
    return bool(
        await ctrl.on_background_deliver(
            chat_id=chat_id, preview=preview, content=content, reply_to_message_id=reply_to_message_id, **route
        )
    )


@_safe(None)
def on_approval_enter(ctrl: Any, *, message_id: str) -> None:
    """Pause CardKit before Hermes sends an actionable native approval card."""
    ctrl.on_approval_enter(message_id=message_id)


@_safe(None)
def on_clarify_enter(ctrl: Any, *, message_id: str, chat_id: str | None = None, session_key: str | None = None) -> None:
    ctrl.on_clarify_enter(message_id=message_id, chat_id=chat_id, session_key=session_key)


@_safe(None)
def on_clarify_exit(ctrl: Any, *, message_id: str, chat_id: str | None = None, session_key: str | None = None) -> None:
    ctrl.on_clarify_exit(message_id=message_id, chat_id=chat_id, session_key=session_key)
