"""Low-level pure CardKit 2.0 formatting primitives and panel chrome. No I/O."""

from __future__ import annotations

import html
from dataclasses import dataclass
from typing import Any

from .model import TurnView
from .numbers import short_count
from .redact import redact

LOCALES = ["zh_cn", "en_us", "ja_jp", "ko_kr"]
_THOUGHT_CHARS = 4000
_SUMMARY_CHARS = 120
_ERROR_CHARS = 600
_DETAIL_CHARS = 160
_NOTE_CHARS = 300
_UNKNOWN = "未知"
_PANEL_PAD = 8  # px inside a panel's 1px border
# The footer starts where panel content starts (border + padding), so ✅ / 🤖 line up with 📊 below them.
_PANEL_INSET = f"0px 0px 0px {_PANEL_PAD + 1}px"


@dataclass(frozen=True, slots=True)
class Bi:
    """A zh/en pair. The English text is the card default; zh_cn overrides it per locale."""

    zh: str
    en: str

    @classmethod
    def same(cls, text: str) -> Bi:
        return cls(text, text)


def _markdown(text: Bi, size: str, *, element_id: str | None = None) -> dict[str, Any]:
    element: dict[str, Any] = {"tag": "markdown", "content": text.en, "text_size": size}
    if text.zh != text.en:
        element["i18n_content"] = {"zh_cn": text.zh}
    if element_id:
        element["element_id"] = element_id
    return element


def _plain(text: Bi) -> dict[str, Any]:
    element: dict[str, Any] = {"tag": "plain_text", "content": text.en}
    if text.zh != text.en:
        element["i18n_content"] = {"zh_cn": text.zh}
    return element


def esc(value: str) -> str:
    """Escape untrusted text for a markdown element: HTML first, then markdown specials."""
    out = html.escape(value, quote=False)
    for ch in "\\`*_[]~":
        out = out.replace(ch, "\\" + ch)
    return out


def fence(value: str) -> str:
    """A fenced code block that its own content cannot close."""
    longest = max((len(run) for run in value.split("\n") if run and set(run) == {"`"}), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}\n{value}\n{ticks}"


def clip(value: str, limit: int, *, single_line: bool = True) -> str:
    """Redact, fold whitespace, and cut at ``limit`` characters (escaping happens afterwards)."""
    text = redact(value)
    text = " ".join(text.split()) if single_line else text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def grey(text: str) -> str:
    return f"<font color='grey'>{text}</font>"


def duration(seconds: float | None, *, whole: bool = False) -> str:
    """``14.4s`` / ``2m 05s`` / ``1h 02m``; ``whole`` drops the decimal for a live clock."""
    if seconds is None or seconds < 0:
        return ""
    if seconds < 60:
        return f"{int(seconds)}s" if whole else f"{seconds:.1f}s"
    minutes, rest = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m {rest:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def step_time(ms: float | None) -> str:
    if ms is None:
        return ""
    return f"{ms:.0f} ms" if ms < 1000 else f"{ms / 1000:.1f} s"


def compact(value: int) -> str:
    """404k / 1M / 4.83B, the same style as the details panel."""
    return short_count(value)


def _id(base: str, view: TurnView) -> str:
    """Per-card element id: Feishu remembers a panel's expanded state by id, so reuse would leak it."""
    return f"{base}_{view.card_key}"[:20] if view.card_key else base


def panel(
    *,
    title: Bi,
    elements: list[dict[str, Any]],
    expanded: bool,
    element_id: str | None = None,
    vertical_spacing: str = "4px",
) -> dict[str, Any]:
    """The original project's native panel chrome: grey notation title, chevron on the right, rounded border."""
    title_el: dict[str, Any] = {"tag": "markdown", "content": title.en, "text_size": "notation"}
    if title.zh != title.en:
        title_el["i18n_content"] = {"zh_cn": title.zh}
    result: dict[str, Any] = {
        "tag": "collapsible_panel",
        "expanded": expanded,
        "header": {
            "title": title_el,
            "vertical_align": "center",
            "icon": {"tag": "standard_icon", "token": "down-small-ccm_outlined", "size": "16px 16px", "color": "grey"},
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "border": {"color": "grey", "corner_radius": "5px"},
        "vertical_spacing": vertical_spacing,
        "padding": f"{_PANEL_PAD}px {_PANEL_PAD}px {_PANEL_PAD}px {_PANEL_PAD}px",
        "elements": elements,
    }
    if element_id:
        result["element_id"] = element_id
    return result
