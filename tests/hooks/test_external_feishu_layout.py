"""The moved platform is patched in place, without recreating a bundled core adapter."""
import shutil
from pathlib import Path

import pytest

from hermes_lark_streaming.hooks.engine import Engine, PatchError
from hermes_lark_streaming.hooks.table import FEISHU_ADAPTER


def test_external_adapter_install_and_uninstall_roundtrip(hermes_source: Path, tmp_path: Path) -> None:
    embedded = hermes_source / FEISHU_ADAPTER
    platform = tmp_path / "feishu"
    platform.mkdir()
    shutil.move(embedded, platform / "adapter.py")
    original = (platform / "adapter.py").read_text()
    engine = Engine(hermes_source, feishu_root=platform)
    plan = engine.install()
    assert {"OUTBOUND_SEND", "OUTBOUND_EDIT", "OUTBOUND_DELETE"} <= set(plan.included)
    assert engine.path(FEISHU_ADAPTER) == platform / "adapter.py"
    assert not embedded.exists()
    assert engine.status().fully_installed and engine.status().up_to_date
    engine.uninstall()
    assert (platform / "adapter.py").read_text() == original
    assert not embedded.exists()


def test_external_adapter_symlink_is_not_followed(tmp_path: Path) -> None:
    platform = tmp_path / "feishu"
    platform.mkdir()
    target = tmp_path / "outside.py"
    target.write_text("original = True\n")
    (platform / "adapter.py").symlink_to(target)
    with pytest.raises(PatchError):
        Engine(tmp_path / "hermes", feishu_root=platform)
    assert target.read_text() == "original = True\n"


def test_cli_default_uses_installed_platform_but_explicit_root_stays_isolated(hermes_source, tmp_path, monkeypatch):
    from hermes_lark_streaming.hooks import cli

    home = tmp_path / "home"
    platform = home / "plugins/feishu"
    platform.mkdir(parents=True)
    embedded = hermes_source / FEISHU_ADAPTER
    shutil.copy2(embedded, platform / "adapter.py")
    monkeypatch.setattr(cli.locate, "hermes_home", lambda: home)
    monkeypatch.setattr(cli.locate, "find_root", lambda root: root or hermes_source)
    assert cli._engine(None).path(FEISHU_ADAPTER) == embedded
    assert cli._engine(hermes_source, platform).path(FEISHU_ADAPTER) == platform / "adapter.py"
    embedded.unlink()
    explicit = cli._engine(hermes_source)
    assert explicit is not None and not explicit.path(FEISHU_ADAPTER).exists()
    automatic = cli._engine(None)
    assert automatic is not None and automatic.path(FEISHU_ADAPTER) == platform / "adapter.py"
