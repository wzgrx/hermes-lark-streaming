"""Pure finished-card details panel rendering (usage, resources, accounts). No I/O."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from .model import Metric, Phase, RenderOptions, Section, TurnView
from .primitives import _UNKNOWN, Bi, _id, _markdown, esc, grey, panel

DETAILS_ID = "details"
_SECTION_NAMES = {"usage": "用量", "resources": "资源", "accounts": "额度"}
_ROW_EMOJI = {"本轮": "📊", "用量": "📊", "累计": "🪙", "模型累计": "🤖", "资源": "🖥️"}
_WINDOW_EMOJI = {"5小时": "⏱️", "每周": "📅", "每月": "🗓️"}
_BAR_CELLS = 8


def known(section: Section) -> Section:
    """Drop what is not known: a metric whose value is unknown, an unknown hint, and notes that say so."""
    metrics = tuple(
        replace(m, hint="" if _UNKNOWN in m.hint else m.hint) for m in section.metrics if m.value != _UNKNOWN
    )
    notes = tuple(n for n in section.notes if _UNKNOWN not in n)
    return replace(section, metrics=metrics, notes=notes)


def _level_color(ratio: float | None) -> str | None:
    if ratio is None:
        return None
    return "red" if ratio >= 0.8 else "orange" if ratio >= 0.5 else None


def _value(metric: Metric, *, colour: bool = False) -> str:
    color = _level_color(metric.ratio) if colour else None
    text = esc(metric.value)
    return f"**<font color='{color}'>{text}</font>**" if color else f"**{text}**"


def _cell(metric: Metric) -> dict[str, Any]:
    """One grid cell: grey label over the bold value."""
    label = esc(metric.label)
    hint = f" {grey(esc(metric.hint))}" if metric.hint else ""
    return {
        "tag": "column", "width": "weighted", "weight": 1, "vertical_align": "top",
        "elements": [_markdown(Bi.same(f"{grey(label)}\n{_value(metric)}{hint}"), "notation")],
    }


def _grid(metrics: list[Metric], columns: int) -> dict[str, Any]:
    """Equal cells in one row; on a narrow screen Feishu regroups them three per row (``trisect``)
    instead of squeezing the row, so a label never breaks away from its value. Every grid in the panel
    has the same column count (empty cells pad the short ones), so the columns line up from row to row."""
    cells = [_cell(m) for m in metrics]
    blank = {
        "tag": "column", "width": "weighted", "weight": 1,  # Feishu drops a column with no elements
        "elements": [{"tag": "markdown", "content": "\u200b", "text_size": "notation"}],
    }
    if -(-len(cells) // 3) == -(-columns // 3):  # pad only when a narrow screen gets no extra, empty row
        cells += [blank] * (columns - len(cells))
    return {
        "tag": "column_set", "flex_mode": "trisect", "horizontal_spacing": "8px", "margin": "0px",
        "columns": cells,
    }


def _groups(section: Section) -> dict[str, list[Metric]]:
    groups: dict[str, list[Metric]] = {}
    for metric in section.metrics:
        groups.setdefault(metric.group or section.title.split(" · ")[0], []).append(metric)
    return groups


def _bar(ratio: float) -> str:
    ratio = min(max(ratio, 0.0), 1.0)
    filled = round(ratio * _BAR_CELLS)
    color = _level_color(ratio) or "blue"
    return f"<font color='{color}'>{'▓' * filled}</font>{grey('░' * (_BAR_CELLS - filled))}"


def _wide(label: str) -> str:
    """ASCII digits as full-width ones, so ``5小时`` is as wide as ``每周`` plus one ideographic space."""
    return label.translate({ord(c): ord(c) + 0xFEE0 for c in "0123456789"})


def _note(lines: list[str]) -> str:
    return grey(" · ".join(esc(n) for n in dict.fromkeys(lines) if n))


def _section_elements(section: Section, columns: int) -> list[dict[str, Any]]:
    """Grid sections: a heading line, then a cell grid per group. Quota: one short bar line per window."""
    out: list[dict[str, Any]] = []
    if section.layout == "bars":
        # Several accounts of one provider arrive as "Go a22 · 5小时": a heading line per account, then
        # its windows by their own names, so every bar still starts at the same x.
        split = [m.label.rsplit(" · ", 1) if " · " in m.label else ["", m.label] for m in section.metrics]
        names = [_wide(window) for _account, window in split]
        width = max((len(n) for n in names), default=0)
        value_width = max((len(m.value) for m in section.metrics), default=0)
        lines, current = [], None
        for m, (account, window), name in zip(section.metrics, split, names, strict=True):
            if account and account != current:
                lines.append(f"**{esc(account)}**")
                current = account
            emoji = _WINDOW_EMOJI.get(window, "🎫")
            pad = "\u3000" * (width - len(name))  # ideographic spaces: every bar starts at the same x
            vpad = "\u2007" * (value_width - len(m.value))  # figure spaces: the reset hints line up too
            m = replace(m, label=name)
            bar = _bar(m.ratio) + " " if m.ratio is not None else ""
            hint = f" {grey('· ' + esc(m.hint))}" if m.hint else ""
            lines.append(f"{emoji} **{esc(m.label)}**{pad} {bar}{vpad}{_value(m, colour=True)}{hint}")
        note = _note([section.title.replace(" · 订阅与额度", ""), *section.notes])
        text = "\n".join([*lines, *([note] if note else [])])
        return [_markdown(Bi.same(text), "notation")]
    for heading, metrics in _groups(section).items():
        emoji = _ROW_EMOJI.get(heading, "")
        out.append(_markdown(Bi.same(f"{emoji} **{esc(heading)}**".strip()), "notation"))
        out.append(_grid(metrics, columns))
    if section.notes:
        out.append(_markdown(Bi.same(_note(list(section.notes))), "notation"))
    return out


def details_element(view: TurnView, opts: RenderOptions) -> dict[str, Any] | None:
    if not opts.show_details or view.phase is Phase.RUNNING or view.continued:
        return None
    parts: list[list[dict[str, Any]]] = []
    names: list[str] = []
    # A scoped quota query can be slow or fail. Keep its status visible without
    # inventing a numeric window; other note-only sections remain hidden.
    sections = [
        s for s in (known(s) for s in view.sections)
        if s.metrics or (s.key == "accounts" and s.layout == "bars" and s.notes)
    ]
    columns = max((len(g) for s in sections if s.layout != "bars" for g in _groups(s).values()), default=0)
    for section in sections:
        parts.append(_section_elements(section, columns))
        names.append(_SECTION_NAMES.get(section.key, section.title.split(" · ")[0]))
    if view.notices:
        parts.append([_markdown(Bi.same("📝 **后台复盘**\n" + "\n".join(esc(n) for n in view.notices)), "notation")])
        names.append("后台复盘")
    if not parts:
        return None
    children: list[dict[str, Any]] = []
    for index, part in enumerate(parts):
        if index:
            children.append({"tag": "hr"})
        children.extend(part)
    title = Bi(grey("📊 详情 · " + " · ".join(names)), grey("📊 Details · " + " · ".join(names)))
    return panel(
        title=title, elements=children, expanded=False, element_id=_id(DETAILS_ID, view),
        vertical_spacing="6px",
    )
