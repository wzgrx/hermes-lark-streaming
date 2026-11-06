import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from hermes_lark_streaming.hooks.engine import Engine, PatchError
from hermes_lark_streaming.hooks.table import INJECTIONS

BG = next(item for item in INJECTIONS if item.name == "BG_DELIVER")
SOURCE = """async def deliver(adapter, source, response, prompt, event_message_id):
    media_files = []
    images, text_content = adapter.extract_images(response)
    await adapter.send(text_content)
"""


@pytest.mark.parametrize("moved", [False, True])
def test_background_delivery_layout_preserves_delivery_and_roundtrip(tmp_path: Path, moved: bool) -> None:
    old = tmp_path / BG.file
    old.parent.mkdir(parents=True)
    old.write_text("# Background delivery moved out of this facade.\n" if moved else SOURCE)
    target = tmp_path / "gateway/run_background.py" if moved else old
    target.write_text(SOURCE)
    before = target.read_text()
    engine = Engine(tmp_path, [BG])
    engine.install()
    assert engine.status().fully_installed
    assert engine.status().items[0].file == str(target.relative_to(tmp_path))
    assert not engine.install().changed
    namespace = {}
    exec(compile(target.read_text(), str(target), "exec"), namespace)
    adapter = SimpleNamespace(extract_images=lambda _: ([], "result"), send=AsyncMock())
    source = SimpleNamespace(platform=SimpleNamespace(value="feishu"), chat_id="chat")
    hook = AsyncMock(return_value=True)
    with patch("hermes_lark_streaming.hooks.bridge.on_background_deliver", hook):
        asyncio.run(namespace["deliver"](adapter, source, "answer", "task", "message"))
    hook.assert_awaited_once_with(chat_id="chat", preview="task", content="result", reply_to_message_id="message")
    adapter.send.assert_not_awaited()
    with patch("hermes_lark_streaming.hooks.bridge.on_background_deliver", AsyncMock(return_value=False)):
        asyncio.run(namespace["deliver"](adapter, source, "answer", "task", "message"))
    adapter.send.assert_awaited_once_with("result")
    engine.uninstall()
    assert target.read_text() == before


def test_declared_new_layout_with_missing_anchor_leaves_both_files_untouched(tmp_path: Path) -> None:
    old = tmp_path / BG.file
    old.parent.mkdir(parents=True)
    old.write_text(SOURCE)
    new = tmp_path / "gateway/run_background.py"
    new.write_text("# A changed upstream layout needs review.\n")
    before = {p: p.read_text() for p in (old, new)}
    with pytest.raises(PatchError, match="BG_DELIVER"):
        Engine(tmp_path, [BG]).install()
    assert {p: p.read_text() for p in (old, new)} == before
