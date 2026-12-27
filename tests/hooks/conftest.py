from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from hermes_lark_streaming.hooks import locate
from hermes_lark_streaming.hooks.engine import Engine

HERMES_SOURCE = Path(os.environ.get("HERMES_MODULAR_SOURCE", Path.home() / ".hermes/hermes-agent"))
FEISHU_SOURCE = locate.find_feishu_root(
    HERMES_SOURCE,
    Path(os.environ["HERMES_FEISHU_SOURCE"]) if "HERMES_FEISHU_SOURCE" in os.environ else None,
    allow_installed=True,
)
SOURCE_ENGINE = Engine(HERMES_SOURCE, feishu_root=FEISHU_SOURCE)
FILES = sorted(SOURCE_ENGINE.files)


def indented(builder: Callable[[], list[str]], indent: str = "    ") -> str:
    return "".join(f"{indent}{line}\n" for line in builder())


@pytest.fixture
def live_source(tmp_path: Path) -> Path:
    """Copy all live targets, including an external adapter, into one isolated tree."""
    if not (HERMES_SOURCE / "gateway/run_turn_runner.py").is_file():
        pytest.skip("modular Hermes source required (set HERMES_MODULAR_SOURCE)")
    root = tmp_path / "hermes"
    for rel in FILES:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SOURCE_ENGINE.path(rel), root / rel)
    return root


@pytest.fixture
def hermes_source(live_source: Path) -> Path:
    """Start with the real sources stripped of any installed hook blocks."""
    Engine(live_source).uninstall()
    return live_source


@pytest.fixture
def controller(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """A fake controller served by ``hermes_lark_streaming.session.get_controller``."""
    ctrl = MagicMock()
    ctrl.enabled = True
    module = sys.modules.get("hermes_lark_streaming.session")
    if module is None:
        module = ModuleType("hermes_lark_streaming.session")
        monkeypatch.setitem(sys.modules, "hermes_lark_streaming.session", module)
    monkeypatch.setattr(module, "get_controller", lambda: ctrl, raising=False)
    return ctrl


@pytest.fixture(autouse=True)
def fresh_metrics() -> Iterator[None]:
    from hermes_lark_streaming.metrics import metrics

    metrics.reset()
    yield
    metrics.reset()
