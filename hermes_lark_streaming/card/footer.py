"""Pure footer status line and meta chip rendering. No I/O."""

from __future__ import annotations

import re
from typing import Any

from .model import Phase, TurnView
from .primitives import _PANEL_INSET, Bi, _markdown, clip, compact, duration, esc, grey

_ROLLING = "5小时"
_DAYS = re.compile(r"剩 (\d+) 天")


def footer_text(view: TurnView) -> Bi:
    """The status line: ``✅ 已完成 · ⏱️ 2m 01s · 🛠️ 2 步 · ❗ 1 步失败``."""
    if view.phase is Phase.FAILED:
        head = ("<font color='red'>❌ **出错**</font>", "<font color='red'>❌ **Error**</font>")
    elif view.phase is Phase.STOPPED:
        head = ("🛑 **已停止**", "🛑 **Stopped**")
    else:
        head = ("✅ **已完成**", "✅ **Completed**")
    zh, en = [head[0]], [head[1]]
    clock = duration(view.elapsed_s)
    if clock:
        zh.append(f"⏱️ {clock}")
        en.append(f"⏱️ {clock}")
    if view.total_steps:
        zh.append(f"🛠️ {view.total_steps} 步")
        en.append(f"🛠️ {view.total_steps} step{'s' if view.total_steps != 1 else ''}")
    if view.failed_steps:
        zh.append(f"❗ <font color='red'>{view.failed_steps} 步失败</font>")
        en.append(f"❗ <font color='red'>{view.failed_steps} failed</font>")
    memories = view.footer.memories  # in the status line: one more footer chip squeezes every chip in two
    if memories is not None:
        zh.append(f"📚 {memories} 条记忆" if memories else "📚 用了记忆")
        en.append(f"📚 {memories} memor{'y' if memories == 1 else 'ies'}" if memories else "📚 memory used")
    return Bi(" · ".join(zh), " · ".join(en))


def footer_chips(view: TurnView) -> list[Bi]:
    """``🤖 model``, ``⏳ 5-hour window``, ``🧠 effort``, ``📑 context``, ``⚡ cache``; five chips fit one row,
    more and Feishu squeezes every chip instead of wrapping one."""
    footer = view.footer
    chips: list[Bi] = []
    if footer.model:
        route = f" · {esc(clip(footer.route, 60))}" if footer.route else ""  # which subscription paid for it
        chips.append(Bi.same(f"🤖 {esc(clip(footer.model, 60))}{route}"))
    window = key_window(view)
    if window is not None:
        chips.append(window)
    if footer.reasoning:
        chips.append(Bi.same(f"🧠 {esc(footer.reasoning)}"))
    if footer.context_used is not None and footer.context_max:
        chips.append(Bi.same(
            f"📑 {compact(footer.context_used)}/{compact(footer.context_max)} "
            f"({footer.context_used / footer.context_max:.0%})"
        ))
    if footer.cache_hit is not None:
        permille = int(footer.cache_hit * 1000 + 1e-9)  # truncated like the details value, so both agree
        hit = f"{'≥' if footer.cache_hit_is_floor else ''}{permille // 10}.{permille % 10}%".replace(".0%", "%")
        chips.append(Bi(f"⚡ 缓存 {hit}", f"⚡ cache {hit}"))
    warning = quota_warning(view)
    if warning is not None:
        chips.append(warning)
    return chips


def key_window(view: TurnView) -> Bi | None:
    """The 5-hour window of the key that served the turn (the route's last hop), e.g. ``⏳ 5小时 37%``;
    orange from 80%, red from 95%, so the switch to the next key or the fallback is no surprise."""
    route = view.footer.route
    section = next((s for s in view.sections if s.key == "accounts"), None)
    if not route or section is None:
        return None
    label = f"{route.split(' → ')[-1].strip()} · {_ROLLING}"
    metric = next((m for m in section.metrics if m.label == label and m.ratio is not None), None)
    if metric is None or metric.ratio is None:
        return None
    pct = f"{int(metric.ratio * 100)}%"
    color = "red" if metric.ratio >= 0.95 else "orange" if metric.ratio >= 0.8 else ""
    zh, en = f"⏳ {_ROLLING} {pct}", f"⏳ 5h {pct}"
    if color:
        zh, en = f"<font color='{color}'>{zh}</font>", f"<font color='{color}'>{en}</font>"
    return Bi(zh, en)


def quota_warning(view: TurnView) -> Bi | None:
    """A coloured chip when the subscription that served this turn is nearly used up.

    Several accounts of one provider rotate (Hermes' credential pool moves on when one is exhausted), so only
    the account with the most headroom counts: one account at 97% beside a fresh one is no reason to worry.
    A fixed-period subscription without a quota API warns in its last three days instead.
    """
    section = next((s for s in view.sections if s.key == "accounts"), None)
    if section is None:
        return None
    worst_window: dict[str, float] = {}
    days_left: int | None = None
    for metric in section.metrics:
        account, _, window = metric.label.rpartition(" · ")
        if window == "订阅期":
            match = _DAYS.match(metric.value)
            days_left = int(match.group(1)) if match else 0 if metric.value == "已到期" else days_left
        elif metric.ratio is not None:
            worst_window[account] = max(worst_window.get(account, 0.0), metric.ratio)
    if worst_window:
        headroom = min(worst_window.values())
        if headroom >= 0.9:
            color = "red" if headroom >= 0.97 else "orange"
            pct = f"{int(headroom * 100)}%"
            return Bi(f"<font color='{color}'>⚠️ 额度 {pct}</font>", f"<font color='{color}'>⚠️ quota {pct}</font>")
    if days_left is not None and days_left <= 3:
        color = "red" if days_left <= 1 else "orange"
        text = "订阅已到期" if days_left == 0 else f"订阅剩 {days_left} 天"
        return Bi(f"<font color='{color}'>⏳ {text}</font>", f"<font color='{color}'>⏳ {days_left}d left</font>")
    return None


def _footer_elements(view: TurnView) -> list[dict[str, Any]]:
    """The status line, then the meta chips as ``flow`` columns: a narrow card moves a whole chip to the
    next row, where free text would break a Chinese word in two."""
    status = _markdown(footer_text(view), "notation")
    status["margin"] = _PANEL_INSET
    out = [status]
    chips = footer_chips(view)
    if chips:
        columns = [
            {
                "tag": "column", "width": "auto", "vertical_align": "center",
                "elements": [_markdown(c if c.zh.startswith("<font") else Bi(grey(c.zh), grey(c.en)), "notation")],
            }
            for c in chips  # a warning chip keeps its own colour
        ]
        out.append({
            "tag": "column_set", "flex_mode": "flow", "horizontal_spacing": "12px", "margin": _PANEL_INSET,
            "columns": columns,
        })
    return out
