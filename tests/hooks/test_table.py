"""Static consistency of the injection table and snippet builders."""

from __future__ import annotations

import ast
import importlib
import re
import time
from types import SimpleNamespace

import pytest

from hermes_lark_streaming.compat import skills_index
from hermes_lark_streaming.hooks.engine import PatchError, render_block, resolve, strip_blocks
from hermes_lark_streaming.hooks.snippets import BRIDGE
from hermes_lark_streaming.hooks.table import INJECTION_NAMES, INJECTIONS

EXPECTED = {
    "NORMALIZE", "START", "COMPLETE", "FOLLOWUP_COMPLETE", "FOLLOWUP_RESULT", "TOOL", "ANSWER", "THINKING",
    "REASONING", "BACKGROUND_REVIEW", "ABORT", "STOP", "FOLD", "INTERRUPT", "BG_DELIVER", "CLARIFY", "APPROVAL",
    "CRON_DELIVER", "OUTBOUND_SEND", "OUTBOUND_EDIT", "OUTBOUND_DELETE", "SKILLS_INDEX", "NESTED_RESET",
}  # fmt: skip


def test_table_covers_every_hook_once() -> None:
    assert set(INJECTION_NAMES) == EXPECTED
    assert len(INJECTION_NAMES) == len(EXPECTED) == 23


def test_only_cron_notice_folding_and_compat_are_optional() -> None:
    optional = ["CRON_DELIVER", "OUTBOUND_SEND", "OUTBOUND_EDIT", "OUTBOUND_DELETE", "SKILLS_INDEX", "NESTED_RESET"]
    assert [i.name for i in INJECTIONS if i.optional] == optional


@pytest.mark.parametrize("injection", INJECTIONS, ids=lambda i: i.name)
def test_snippet_imports_exactly_its_declared_bridge_names(injection) -> None:
    body = "\n".join(injection.snippet())
    imported: set[str] = set()
    for node in ast.walk(ast.parse("def f():\n" + "\n".join("    " + line for line in injection.snippet()))):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("hermes_lark_streaming."):
            prefix = "" if node.module == BRIDGE else node.module.removeprefix("hermes_lark_streaming.") + "."
            module = importlib.import_module(node.module)
            for alias in node.names:
                assert callable(getattr(module, alias.name))
                imported.add(prefix + alias.name)
    assert imported == set(injection.bridge), body
    assert "hermes_lark_streaming.patch" not in body


@pytest.mark.parametrize("injection", INJECTIONS, ids=lambda i: i.name)
def test_rendered_block_is_markered_and_strippable(injection) -> None:
    block = render_block(injection, "        ")
    lines = block.splitlines()
    assert lines[0].strip() == injection.begin and lines[-1].strip() == injection.end
    assert strip_blocks("x = 1\n" + block + "y = 2\n") == "x = 1\ny = 2\n"
    assert re.fullmatch(r"# HERMES_LARK_[A-Z_]+_BEGIN", injection.begin)


def test_every_hook_logs_through_exception_guard() -> None:
    for injection in INJECTIONS:
        text = "\n".join(injection.snippet())
        assert "injected hook failed:" in text, injection.name


def test_skills_index_only_changes_compact_categories(monkeypatch) -> None:
    injection = next(i for i in INJECTIONS if i.name == "SKILLS_INDEX")
    source = (
        "def _render_skills_index(skills_by_category, compact_categories, available_tools, unloadable=()):\n"
        + render_block(injection, "    ")
        + "    return compact_categories, available_tools, unloadable\n"
    )
    namespace = {}
    exec(source, namespace)
    monkeypatch.setattr(skills_index, "configured_mode", lambda source: skills_index.NAMES_ONLY)
    tools, unloaded = {"web_search"}, ["other"]
    result = namespace["_render_skills_index"]({"dev/tools": []}, None, tools, unloaded)
    assert result == (frozenset({"dev"}), tools, unloaded)


def test_nested_reset_fallback_is_scoped_and_rejects_ambiguity() -> None:
    injection = next(i for i in INJECTIONS if i.name == "NESTED_RESET")
    source = """def other():
    return context
def extract_api_error_context(error):
    def nested():
        return context
    context = {}
    return context
"""
    site = resolve(injection, source)
    lines = source.splitlines(keepends=True)
    lines.insert(site.index, render_block(injection, site.indent))
    namespace = {}
    exec("".join(lines), namespace)
    future = int(time.time()) + 3600
    error = SimpleNamespace(body={"error": {"details": {"reset_at": future}}})
    assert namespace["extract_api_error_context"](error) == {"reset_at": future}
    with pytest.raises(PatchError, match="2 candidates"):
        resolve(injection, source + "    return context\n")
    with pytest.raises(PatchError, match="cannot find"):
        resolve(injection, source.replace("return context", "return context.copy()"))
