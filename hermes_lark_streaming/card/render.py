"""Card 2.0 renderer (v3, the original project's look): ``TurnView`` in, card JSON out. Pure functions, no I/O.

The card is a timeline in arrival order, with no header:

    💭 思考了 1.6s            collapsible reasoning
    answer text
    🛠️ 工具执行 · 3 步 · (5.7s) collapsible tool list: icon, **Terminal (297 ms)** · 成功, grey command line
    answer text …
    ─────────
    ✅ 已完成 · 10.4s · 20.0K/1.0M (2%) · deepseek-v4-flash     one footer line
    📊 详情                     collapsed usage / resources / quota (finished cards only)

While streaming, a grey live line at the bottom says what is happening; new blocks are inserted above it.
"""

from __future__ import annotations

from typing import Any

from .detail_panel import (
    DETAILS_ID as DETAILS_ID,
)
from .detail_panel import (
    _bar as _bar,
)
from .detail_panel import (
    _cell as _cell,
)
from .detail_panel import (
    _grid as _grid,
)
from .detail_panel import (
    _groups as _groups,
)
from .detail_panel import (
    _level_color as _level_color,
)
from .detail_panel import (
    _note as _note,
)
from .detail_panel import (
    _section_elements as _section_elements,
)
from .detail_panel import (
    _value as _value,
)
from .detail_panel import (
    _wide as _wide,
)
from .detail_panel import (
    details_element as details_element,
)
from .detail_panel import (
    known as known,
)
from .footer import (
    _footer_elements as _footer_elements,
)
from .footer import (
    footer_chips as footer_chips,
)
from .footer import (
    footer_text as footer_text,
)
from .footer import (
    key_window as key_window,
)
from .footer import (
    quota_warning as quota_warning,
)
from .model import BlockKind, Phase, RenderOptions, StepStatus, TurnView
from .primitives import (
    _DETAIL_CHARS as _DETAIL_CHARS,
)
from .primitives import (
    _ERROR_CHARS as _ERROR_CHARS,
)
from .primitives import (
    _NOTE_CHARS as _NOTE_CHARS,
)
from .primitives import (
    _PANEL_INSET as _PANEL_INSET,
)
from .primitives import (
    _PANEL_PAD as _PANEL_PAD,
)
from .primitives import (
    _SUMMARY_CHARS as _SUMMARY_CHARS,
)
from .primitives import (
    _THOUGHT_CHARS as _THOUGHT_CHARS,
)
from .primitives import (
    _UNKNOWN as _UNKNOWN,
)
from .primitives import (
    LOCALES as LOCALES,
)
from .primitives import (
    Bi as Bi,
)
from .primitives import (
    _id as _id,
)
from .primitives import (
    _markdown as _markdown,
)
from .primitives import (
    _plain as _plain,
)
from .primitives import (
    clip as clip,
)
from .primitives import (
    compact as compact,
)
from .primitives import (
    duration as duration,
)
from .primitives import (
    esc as esc,
)
from .primitives import (
    fence as fence,
)
from .primitives import (
    grey as grey,
)
from .primitives import (
    panel as panel,
)
from .primitives import (
    step_time as step_time,
)
from .timeline import (
    _agent_elements as _agent_elements,
)
from .timeline import (
    _agents_panel as _agents_panel,
)
from .timeline import (
    _answer as _answer,
)
from .timeline import (
    _error_elements as _error_elements,
)
from .timeline import (
    _expanded as _expanded,
)
from .timeline import (
    _fold_steps as _fold_steps,
)
from .timeline import (
    _folded_steps_line as _folded_steps_line,
)
from .timeline import (
    _note_element as _note_element,
)
from .timeline import (
    _step_elements as _step_elements,
)
from .timeline import (
    _thought_panel as _thought_panel,
)
from .timeline import (
    _tools_panel as _tools_panel,
)
from .timeline import (
    block_elements as block_elements,
)
from .timeline import (
    job_elements as job_elements,
)

STATUS_ID = "live"  # the trailing live line while streaming
TODO_ID = "todo"  # the task list sits just above the live line; new blocks are inserted above it
STOP_ID = "stop"  # the stop button under the live line, only while the turn runs
RETRY_ID = "retry"  # the retry button under a failed or stopped card

ELEMENT_LIMIT = 200  # CardKit hard cap on elements per card, counted over every nested tag
ELEMENT_BUDGET = 160  # hand over to a fresh card before the live card gets this big
_STREAMING_CONFIG = {
    "print_frequency_ms": {"default": 15},
    "print_step": {"default": 1},
    "print_strategy": "fast",
}

_EMPTY_ANSWER = {
    Phase.DONE: Bi("完成。", "Done."),
    Phase.FAILED: Bi("本轮失败,没有可显示的回答。", "The turn failed before producing an answer."),
    Phase.STOPPED: Bi("已停止。", "Stopped."),
}
_TODO_MARK = {"completed": "✅", "in_progress": "⏳", "cancelled": "🚫", "pending": "⬜"}
_TODO_LIMIT = 20
_PANEL_FIELDS = ("header", "elements", "border")


def live_text(view: TurnView) -> Bi:
    clock = duration(view.elapsed_s, whole=True)
    running = next((s for s in reversed(view.steps) if s.status is StepStatus.RUNNING), None)
    if running is not None:
        zh, en = f"正在执行 {esc(clip(running.name, 40))}", f"Running {esc(clip(running.name, 40))}"
        if view.running_s is not None and view.running_s >= 5:  # a slow command: show how long it has run
            took = duration(view.running_s, whole=True)
            zh, en = f"{zh} · 已 {took}", f"{en} · {took}"
    else:
        zh, en = "处理中", "Working"
    counter = f"{view.finished_steps}/{view.total_steps}" if view.total_steps else ""
    parts_zh = [p for p in (zh, f"步骤 {counter}" if counter else "", clock) if p]
    parts_en = [p for p in (en, f"step {counter}" if counter else "", clock) if p]
    return Bi(grey("⏳ " + " · ".join(parts_zh)), grey("⏳ " + " · ".join(parts_en)))


def status_element(view: TurnView, opts: RenderOptions) -> dict[str, Any]:
    return _markdown(live_text(view), "notation", element_id=STATUS_ID)


def interrupted_status() -> dict[str, Any]:
    """The live line of a card whose turn died with the gateway (killed, crashed, restarted mid-turn)."""
    text = Bi(
        "<font color='orange'>⚠️ 本轮回复已中断 · 网关重启或异常退出 · 内容可能不完整 · 请重新发送</font>",
        "<font color='orange'>⚠️ Interrupted · the gateway restarted or exited · reply may be incomplete</font>",
    )
    return _markdown(text, "notation", element_id=STATUS_ID)


def _config(opts: RenderOptions, *, streaming: bool, summary: str) -> dict[str, Any]:
    config: dict[str, Any] = {
        "width_mode": opts.width_mode,
        "update_multi": True,
        "locales": LOCALES,
        "summary": {"content": summary or "…"},
    }
    if streaming:
        config["streaming_mode"] = True
        config["streaming_config"] = _STREAMING_CONFIG
    return config


def _summary(view: TurnView) -> str:
    for block in reversed(view.blocks):
        if block.kind is BlockKind.ANSWER:
            plain = " ".join(block.text.replace("```", " ").split())
            if plain:
                return plain[:_SUMMARY_CHARS]
    return {Phase.FAILED: "本轮失败", Phase.STOPPED: "已停止"}.get(view.phase, "处理中…")


def streaming_elements(view: TurnView, opts: RenderOptions) -> list[dict[str, Any]]:
    """Every element of the live card, in order; all carry ids so the pipeline can diff them."""
    todo = todo_element(view, streaming=True)
    return [*block_elements(view, opts, streaming=True), *([todo] if todo else []), status_element(view, opts),
            stop_button()]


def retry_button(turn: str) -> dict[str, Any]:
    """Under a failed or stopped card. The click reaches Hermes as ``/card button {"lark_card": "retry", ...}``;
    the plugin's inbound hook turns it into the turn's own message again (Hermes' ``/retry`` finds nothing
    after a stop: the stopped turn is discarded from the transcript)."""
    return {
        "tag": "button",
        "element_id": RETRY_ID,
        "text": {"tag": "plain_text", "content": "🔁 重试", "i18n_content": {"en_us": "🔁 Retry"}},
        "type": "default",
        "size": "small",
        "behaviors": [{"type": "callback", "value": {"lark_card": "retry", "turn": turn}}],
    }


def stop_button() -> dict[str, Any]:
    """Hermes' Feishu adapter turns the click into ``/card button {"lark_card": "stop"}``; the plugin's inbound
    hook rewrites that to ``/stop``, which Hermes honours even while the turn is busy."""
    return {
        "tag": "button",
        "element_id": STOP_ID,
        "text": {"tag": "plain_text", "content": "⏹ 停止", "i18n_content": {"en_us": "⏹ Stop"}},
        "type": "default",
        "size": "small",
        "behaviors": [{"type": "callback", "value": {"lark_card": "stop"}}],
    }


def todo_id(view: TurnView) -> str:
    return _id(TODO_ID, view)


def todo_element(view: TurnView, *, streaming: bool) -> dict[str, Any] | None:
    """``📋 任务清单 · 3/7``: the agent's own plan, so a long task shows where it stands."""
    items = [t for t in view.todos if t.content.strip()]
    if not items:
        return None
    done = sum(t.status == "completed" for t in items)
    active = sum(t.status != "cancelled" for t in items)
    lines = []
    for item in items[:_TODO_LIMIT]:
        text = esc(clip(item.content, 80))
        if item.status == "completed" or item.status == "cancelled":
            text = grey(f"~~{text}~~")
        elif item.status == "in_progress":
            text = f"**{text}**"
        lines.append(("　" if item.child else "") + f"{_TODO_MARK.get(item.status, '⬜')} {text}")
    if len(items) > _TODO_LIMIT:
        lines.append(grey(f"… 另有 {len(items) - _TODO_LIMIT} 项"))
    body = _markdown(Bi.same("\n".join(lines)), "notation")
    title = Bi(grey(f"📋 任务清单 · {done}/{active} 完成"), grey(f"📋 Tasks · {done}/{active} done"))
    return panel(title=title, elements=[body], expanded=streaming, element_id=todo_id(view))


def render_streaming(view: TurnView, opts: RenderOptions | None = None) -> dict[str, Any]:
    """Live card for CardKit creation; the pipeline then inserts and patches elements by id."""
    opts = opts or RenderOptions()
    return {
        "schema": "2.0",
        "config": _config(opts, streaming=True, summary="处理中…"),
        "body": {"elements": streaming_elements(view, opts)},
    }


def render_final(view: TurnView, opts: RenderOptions | None = None) -> dict[str, Any]:
    """Terminal card for a full-card update (also used for a sealed, rolled-over card)."""
    opts = opts or RenderOptions()
    elements = block_elements(view, opts, streaming=False)
    todo = todo_element(view, streaming=False)
    if todo is not None and not view.continued:
        elements.append(todo)
    if view.outputs and not view.continued:
        names = " · ".join(esc(clip(name, 40)) for name in view.outputs[:8])
        more = f" · 等 {len(view.outputs)} 个" if len(view.outputs) > 8 else ""
        elements.append(_markdown(Bi(grey(f"📎 产出 · {names}{more}"), grey(f"📎 Files · {names}")), "notation"))
    if view.continued:
        elements.append(_markdown(Bi(grey("↪ 内容见下一张卡片"), grey("↪ Continued on the next card")), "notation"))
    else:
        if not any(b.kind in (BlockKind.ANSWER, BlockKind.ERROR) and (b.text.strip() or b.label)
                   for b in view.blocks):
            phase = view.phase if view.phase.terminal else Phase.DONE
            elements.append(_markdown(_EMPTY_ANSWER[phase], opts.text_size))
        elements.append({"tag": "hr"})
        elements.extend(_footer_elements(view))
        if view.phase in (Phase.FAILED, Phase.STOPPED) and view.retry_of:
            elements.append(retry_button(view.retry_of))
        details = details_element(view, opts)
        if details:
            elements.append(details)
    return {
        "schema": "2.0",
        "config": _config(opts, streaming=False, summary=_summary(view)),
        "body": {"elements": elements},
    }


def partial_for(element: dict[str, Any], *, reset_state: bool = False) -> dict[str, Any]:
    """Fields for a ``partial_update_element``; panels keep the reader's expanded state unless ``reset_state``."""
    if element.get("tag") == "collapsible_panel":
        fields = {k: element[k] for k in _PANEL_FIELDS if k in element}
        if reset_state:
            fields["expanded"] = element["expanded"]
        return fields
    return {k: element[k] for k in ("content", "i18n_content") if k in element}


def count_elements(node: Any) -> int:
    """Count tagged nodes the way CardKit does for its element cap."""
    if isinstance(node, dict):
        own = 1 if "tag" in node else 0
        return own + sum(count_elements(v) for v in node.values())
    if isinstance(node, list):
        return sum(count_elements(v) for v in node)
    return 0
