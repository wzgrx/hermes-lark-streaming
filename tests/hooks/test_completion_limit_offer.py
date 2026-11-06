from pathlib import Path

import pytest

from hermes_lark_streaming.hooks.engine import Engine


@pytest.mark.parametrize("delivery", ["_hmwa_deliver_turn_response", "_deliver_turn_response_then_limit_offer"])
def test_completion_precedes_both_delivery_paths(hermes_source: Path, delivery: str) -> None:
    path = hermes_source / "gateway/run_turn.py"
    original = path.read_text()
    for old in ("_hmwa_deliver_turn_response", "_deliver_turn_response_then_limit_offer"):
        original = original.replace("return await self." + old + "(", "return await self." + delivery + "(")
    path.write_text(original)
    engine = Engine(hermes_source)
    engine.install()
    rendered = path.read_text()
    assert rendered.count("# HERMES_LARK_COMPLETE_BEGIN") == 1
    assert rendered.index("# HERMES_LARK_COMPLETE_END") < rendered.index("return await self." + delivery + "(")
    assert engine.status().fully_installed
    assert not engine.install().changed
    engine.uninstall()
    assert path.read_text() == original
