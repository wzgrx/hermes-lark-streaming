"""Pure timeline block rendering (thoughts, tools, subagents, answers, notes, errors, jobs). No I/O."""

from __future__ import annotations

from typing import Any

from .markdown import downgrade_tables, optimize_markdown_style, split_long_text
from .model import AgentStatus, Block, BlockKind, Phase, RenderOptions, Step, StepStatus, Subagent, TurnView
from .primitives import (
    _DETAIL_CHARS,
    _ERROR_CHARS,
    _NOTE_CHARS,
    _THOUGHT_CHARS,
    Bi,
    _id,
    _markdown,
    clip,
    duration,
    esc,
    fence,
    grey,
    panel,
    step_time,
)
from .redact import redact

_STATUS = {
    StepStatus.RUNNING: ("turquoise", "运行中", "Running"),
    StepStatus.OK: ("green", "成功", "Succeeded"),
    StepStatus.FAILED: ("red", "失败", "Failed"),
    StepStatus.UNCONFIRMED: ("orange", "结果未确认", "Unconfirmed"),
}
_VISIBLE_STEPS = 8  # per tools panel; long runs otherwise exhaust the card's element budget
_AGENT_STATUS = {
    AgentStatus.RUNNING: ("⏳", "turquoise", "运行中", "Running"),
    AgentStatus.OK: ("✅", "green", "完成", "Done"),
    AgentStatus.FAILED: ("❌", "red", "失败", "Failed"),
}


def _expanded(view: TurnView, opts: RenderOptions, *, failed: bool = False) -> bool:
    if view.phase is Phase.RUNNING and not view.continued:
        return True  # the reader follows along while the turn runs
    if opts.process == "open":
        return True
    if opts.process == "closed":
        return False
    return failed


def _thought_panel(block: Block, view: TurnView, opts: RenderOptions) -> dict[str, Any]:
    if block.open:
        title = Bi(grey("💭 思考中…"), grey("💭 Thinking…"))
    elif block.elapsed_s:
        d = duration(block.elapsed_s)
        title = Bi(grey(f"💭 思考了 {d}"), grey(f"💭 Thought for {d}"))
    else:
        title = Bi(grey("💭 思考"), grey("💭 Thought"))
    text = block.text.strip()
    if len(text) > _THOUGHT_CHARS:
        text = "…" + text[-_THOUGHT_CHARS:]
    body = _markdown(Bi.same(optimize_markdown_style(text) or " "), "notation", element_id=_id(block.key + "t", view))
    return panel(
        title=title, elements=[body], expanded=_expanded(view, opts), element_id=_id(block.key, view),
        vertical_spacing="8px",
    )


def _step_elements(step: Step) -> list[dict[str, Any]]:
    color, zh, en = _STATUS[step.status]
    timing = step_time(step.elapsed_ms)
    name = esc(clip(step.name, 40)) + (f" ({timing})" if timing else "")
    title_text: dict[str, Any] = {
        "tag": "lark_md",
        "content": f"**{name}** · <font color='{color}'>{en}</font>",
        "i18n_content": {"zh_cn": f"**{name}** · <font color='{color}'>{zh}</font>"},
        "text_size": "notation",
    }
    elements: list[dict[str, Any]] = [{
        "tag": "div",
        "icon": {"tag": "standard_icon", "token": step.icon, "color": "grey"},
        "text": title_text,
    }]
    if step.summary:
        elements.append({
            "tag": "div",
            "margin": "0px 0px 0px 22px",
            "text": {
                "tag": "plain_text", "content": clip(step.summary, _DETAIL_CHARS), "text_color": "grey",
                "text_size": "notation",
            },
        })
    if step.status is StepStatus.FAILED and step.error:
        error = fence(clip(step.error, _ERROR_CHARS, single_line=False))
        elements.append({
            "tag": "div",
            "margin": "0px 0px 0px 22px",
            "text": {
                "tag": "lark_md", "content": f"**Error**\n{error}",
                "i18n_content": {"zh_cn": f"**错误**\n{error}"}, "text_size": "notation",
            },
        })
    return elements


def _fold_steps(steps: tuple[Step, ...]) -> tuple[list[Step], list[Step]]:
    """``(shown, folded)``: the latest steps in full; earlier successes fold into one line, failures never do."""
    if len(steps) <= _VISIBLE_STEPS:
        return list(steps), []
    early, late = steps[:-_VISIBLE_STEPS], steps[-_VISIBLE_STEPS:]
    kept = [s for s in early if s.status is not StepStatus.OK]
    return [*kept, *late], [s for s in early if s.status is StepStatus.OK]


def _folded_steps_line(folded: list[Step]) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for step in folded:
        counts[step.name] = counts.get(step.name, 0) + 1
    top = sorted(counts.items(), key=lambda kv: -kv[1])[:3]
    zh = " · ".join(f"{esc(clip(name, 24))} {n} 次" for name, n in top)
    en = " · ".join(f"{esc(clip(name, 24))} x{n}" for name, n in top)
    return _markdown(
        Bi(grey(f"… 前 {len(folded)} 步已完成 · {zh}"), grey(f"… {len(folded)} earlier steps · {en}")),
        "notation",
    )


def _tools_panel(block: Block, view: TurnView, opts: RenderOptions) -> dict[str, Any]:
    count = len(block.steps)
    failed = sum(s.status is StepStatus.FAILED for s in block.steps)
    zh = f"🛠️ 工具执行 · {count} 步"
    en = f"🛠️ Tool use · {count} step{'s' if count != 1 else ''}"
    if block.elapsed_s and not block.open:
        zh += f" · ({duration(block.elapsed_s)})"
        en += f" · ({duration(block.elapsed_s)})"
    tail_zh = f" <font color='red'>· {failed} 失败</font>" if failed else ""
    tail_en = f" <font color='red'>· {failed} failed</font>" if failed else ""
    children: list[dict[str, Any]] = []
    shown, folded = _fold_steps(block.steps)
    if folded:
        children.append(_folded_steps_line(folded))
    for step in shown:
        children.extend(_step_elements(step))
    return panel(
        title=Bi(grey(zh) + tail_zh, grey(en) + tail_en),
        elements=children or [_markdown(Bi.same(" "), "notation")],
        expanded=_expanded(view, opts, failed=bool(failed)), element_id=_id(block.key, view),
    )


def _agent_elements(agent: Subagent) -> list[dict[str, Any]]:
    mark, color, zh, en = _AGENT_STATUS[agent.status]
    goal = esc(clip(agent.goal, 50)) or f"子代理 {agent.index}"
    head = f"{mark} **#{agent.index} {goal}**"
    elements: list[dict[str, Any]] = [_markdown(
        Bi(f"{head} · <font color='{color}'>{zh}</font>", f"{head} · <font color='{color}'>{en}</font>"), "notation",
    )]
    detail = [f"{agent.tools} 步"] if agent.tools else []
    if agent.elapsed_s and agent.elapsed_s >= 1:
        detail.append(duration(agent.elapsed_s, whole=agent.status is AgentStatus.RUNNING))
    if agent.status is AgentStatus.RUNNING and agent.recent:
        detail.append("最近 " + ", ".join(agent.recent))
    elif agent.summary:
        detail.append(agent.summary)
    if detail:
        elements.append({
            "tag": "div",
            "margin": "0px 0px 0px 22px",
            "text": {
                "tag": "plain_text", "content": clip(" · ".join(detail), _DETAIL_CHARS), "text_color": "grey",
                "text_size": "notation",
            },
        })
    return elements


def _agents_panel(block: Block, view: TurnView, opts: RenderOptions) -> dict[str, Any]:
    """One delegate_task batch: a row per subagent. It stays open while any of them still runs, even on a
    finished card (background subagents keep reporting after the parent turn ended)."""
    agents = block.agents
    running = sum(a.status is AgentStatus.RUNNING for a in agents)
    failed = sum(a.status is AgentStatus.FAILED for a in agents)
    done = len(agents) - running - failed
    zh, en = f"🔀 子代理 · {len(agents)} 个", f"🔀 Subagents · {len(agents)}"
    if running:
        zh += f" · {running} 运行中" + (f" · {done} 完成" if done else "")
        en += f" · {running} running" + (f" · {done} done" if done else "")
    else:
        longest = max((a.elapsed_s or 0.0 for a in agents), default=0.0)
        zh += " · 全部完成" if not failed else ""
        en += " · all done" if not failed else ""
        if longest:
            zh += f" · ({duration(longest)})"
            en += f" · ({duration(longest)})"
    tail_zh = f" <font color='red'>· {failed} 失败</font>" if failed else ""
    tail_en = f" <font color='red'>· {failed} failed</font>" if failed else ""
    children: list[dict[str, Any]] = []
    for agent in agents:
        children.extend(_agent_elements(agent))
    return panel(
        title=Bi(grey(zh) + tail_zh, grey(en) + tail_en),
        elements=children or [_markdown(Bi.same(" "), "notation")],
        expanded=bool(running) or _expanded(view, opts, failed=bool(failed)),
        element_id=_id(block.key, view),
    )


def _answer(block: Block, view: TurnView, opts: RenderOptions, *, streaming: bool) -> list[dict[str, Any]]:
    content = downgrade_tables(optimize_markdown_style(block.text))
    if streaming:
        return [{
            "tag": "markdown", "content": content or " ", "text_size": opts.text_size,
            "element_id": _id(block.key, view),
        }]
    return [
        {"tag": "markdown", "content": chunk, "text_size": opts.text_size}
        for chunk in split_long_text(content) if chunk.strip()
    ]


def _note_element(block: Block, view: TurnView) -> dict[str, Any]:
    """The user's mid-turn message, shown where it arrived so the answer after it reads in context; or, with a
    label, the reason a Hermes-generated turn (subagent results, a background process) exists."""
    text = esc(clip(redact(block.text), _NOTE_CHARS))
    if block.notice:
        return _markdown(Bi.same(grey(f"📣 {text}")), "notation", element_id=_id(block.key, view))
    if block.label:
        line = f"**{esc(block.label)}** {grey('· ' + text)}" if text else f"**{esc(block.label)}**"
        return _markdown(Bi.same(line), "notation", element_id=_id(block.key, view))
    return _markdown(
        Bi(f"{grey('💬 你补充 · ')}{text}", f"{grey('💬 You added: ')}{text}"), "notation",
        element_id=_id(block.key, view),
    )


def _error_elements(block: Block, view: TurnView) -> list[dict[str, Any]]:
    """``❌ 暂时没有可用线路 · …`` in red, then Hermes' own error text folded: it is long, English and
    mostly for diagnosis."""
    out = [_markdown(
        Bi.same(f"<font color='red'>❌ {esc(clip(block.label, 300))}</font>"), "normal_v2",
        element_id=_id(block.key, view),
    )]
    raw = block.text.strip()
    if raw:
        out.append(panel(
            title=Bi(grey("📄 原始报错"), grey("📄 Raw error")),
            elements=[_markdown(Bi.same(grey(esc(clip(redact(raw), 3000)))), "notation")],
            expanded=False, element_id=_id(f"{block.key}x", view),
        ))
    return out


def job_elements(description: str, job: str, *, element_id: str = "") -> list[dict[str, Any]]:
    """``🧵 后台任务 · wchat-play-l3 · l3-run-all.sh · 128 并发`` and a stop button: a detached job keeps
    running (and spending a subscription) after the turn ends."""
    line = _markdown(
        Bi(
            f"🧵 **后台任务** {grey('· ' + esc(clip(description, 120)))}",
            f"🧵 **Background job** {grey('· ' + esc(clip(description, 120)))}",
        ),
        "notation",
        element_id=element_id,
    )
    button: dict[str, Any] = {
        "tag": "button",
        "text": {"tag": "plain_text", "content": "⏹ 停止任务", "i18n_content": {"en_us": "⏹ Stop job"}},
        "type": "danger",
        "size": "small",
        "behaviors": [{"type": "callback", "value": {"lark_card": "stopjob", "job": job}}],
    }
    if element_id:
        button["element_id"] = f"{element_id}s"
    return [line, button]


def block_elements(view: TurnView, opts: RenderOptions, *, streaming: bool) -> list[dict[str, Any]]:
    elements: list[dict[str, Any]] = []
    for block in view.blocks:
        if block.kind is BlockKind.ANSWER:
            if block.text.strip() or streaming:
                elements.extend(_answer(block, view, opts, streaming=streaming))
        elif block.kind is BlockKind.NOTE:
            if block.text.strip() or block.label:
                elements.append(_note_element(block, view))
        elif block.kind is BlockKind.ERROR:
            elements.extend(_error_elements(block, view))
        elif block.kind is BlockKind.JOB:
            elements.extend(job_elements(block.label, block.job, element_id=_id(block.key, view)))
        elif not opts.show_process:
            continue
        elif block.kind is BlockKind.THOUGHT and block.text.strip():
            elements.append(_thought_panel(block, view, opts))
        elif block.kind is BlockKind.TOOLS and block.steps:
            elements.append(_tools_panel(block, view, opts))
        elif block.kind is BlockKind.AGENTS and block.agents:
            elements.append(_agents_panel(block, view, opts))
    return elements
