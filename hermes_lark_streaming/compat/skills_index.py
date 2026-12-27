"""``skills.index_mode: names_only``: list every skill by name only in the system prompt.

Hermes renders each skill's description into the always-on index. With this mode set, every category is
rendered as one names-only line, which keeps the prompt short; skills still load through ``skill_view``.
"""

from __future__ import annotations

from typing import Any

from ..config import ConfigSource

MODE_KEY = "index_mode"
NAMES_ONLY = "names_only"


def configured_mode(source: ConfigSource | None = None) -> str:
    skills = (source or ConfigSource()).raw().get("skills")
    mode = str(skills.get(MODE_KEY) or "").strip().lower() if isinstance(skills, dict) else ""
    return mode if mode == NAMES_ONLY else "full"


def compact_categories_for(
    skills_by_category: dict[str, Any], compact_categories: Any, source: ConfigSource | None = None
) -> Any:
    if configured_mode(source) == NAMES_ONLY and skills_by_category:
        return frozenset(category.split("/", 1)[0] for category in skills_by_category)
    return compact_categories
