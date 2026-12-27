"""verify / install / uninstall / restore / status for the Hermes source injection."""

from __future__ import annotations

import argparse
import importlib
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from . import locate
from .engine import Engine, PatchError

COMMANDS = ("verify", "install", "uninstall", "restore", "status")
USAGE = """\
  install    Inject hooks into Hermes and the Feishu adapter
  uninstall  Remove injected hooks (also removes 0.x markers)
  restore    Remove hooks; fall back to the clean backup if markers are malformed
  status     Show injection status
  verify     Check compatibility without writing
  report     Send a usage card to a chat: report --chat oc_xxx [--period day|week] [--dry-run]"""


def load_hermes_environment() -> None:
    """Load the active Hermes profile environment for standalone CLI commands."""
    env_path = locate.hermes_home() / ".env"
    if not env_path.is_file():
        return
    try:
        dotenv = importlib.import_module("dotenv")
    except ImportError:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.removeprefix("export ").partition("=")
            key, value = key.strip(), value.strip()
            if not sep or not key:
                continue
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            os.environ.setdefault(key, value)
    else:
        dotenv.load_dotenv(env_path, override=False)


def _engine(root: Path | None, feishu_root: Path | None = None) -> Engine | None:
    try:
        resolved_root = locate.find_root(root)
        platform = locate.find_feishu_root(
            resolved_root, feishu_root, allow_installed=root is None and feishu_root is None
        )
        return Engine(resolved_root, feishu_root=platform)
    except (locate.LayoutError, PatchError, OSError) as exc:
        print(f"Error: {exc}")
        return None


def cmd_verify(engine: Engine) -> int:
    print(f"Target: {engine.root}")
    print("Checking compatibility...")
    plan = engine.verify()
    for name, reason in plan.skipped.items():
        print(f"Optional hook {name} skipped: {reason}")
    if not plan.ok:
        for error in plan.errors:
            print(f"Incompatible: {error}")
        return 1
    print(f"Compatible ({len(plan.included)} injection points).")
    status = engine.status()
    if status.installed and not status.up_to_date:
        print("Installed hooks are out of date with this plugin version; run install to refresh them.")
    return 0


def cmd_install(engine: Engine) -> int:
    try:
        plan = engine.install()
    except PatchError as exc:
        print(f"Install failed: {exc}")
        return 1
    for name, reason in plan.skipped.items():
        print(f"Optional hook {name} skipped: {reason}")
    if plan.changed:
        print(f"Patch applied ({len(plan.included)} hooks in {len(plan.changed)} files).")
    else:
        print("Already patched.")
    return 0


def cmd_uninstall(engine: Engine) -> int:
    try:
        changed = engine.uninstall()
    except PatchError as exc:
        print(f"Remove failed: {exc}")
        return 1
    print("Patch removed." if changed else "Not patched.")
    return 0


def cmd_restore(engine: Engine) -> int:
    try:
        changed = engine.restore()
    except PatchError as exc:
        print(f"Restore failed: {exc}")
        return 1
    print("Restored." if changed else "Nothing to restore.")
    return 0


def cmd_status(engine: Engine) -> int:
    status = engine.status()
    print(f"Patched: {'yes' if status.installed else 'no'}")
    print(f"Target:  {status.root}")
    for item in status.items:
        label = item.name.lower()
        if item.present:
            where = Path(item.file).name
        elif item.count:
            where = f"DUPLICATED x{item.count}"
        else:
            where = "SKIPPED" if item.skipped else "MISSING"
        print(f"  {label}: {where}")
    if status.unknown_markers:
        print(f"Unknown markers: {', '.join(status.unknown_markers)}")
    print(f"Up to date: {'yes' if status.up_to_date else 'no (run install)'}")
    managed = any("/installs/" in e and "/environments/" in e and "site-packages" in e for e in sys.path)
    if managed:
        print("Hermes Python: managed PM runtime (use ~/.local/bin/hermes --run-module hermes_lark_streaming ...)")
    elif (python := locate.hermes_python()) is not None:
        print(f"Hermes Python: {python}")
        current = Path(sys.executable).resolve()
        if current != python.resolve():
            print(f"  warning: running under {current}, but Hermes uses {python}")
            print(f"  rerun commands with: {python} -m hermes_lark_streaming ...")
    return 0


_HANDLERS: dict[str, Callable[[Engine], int]] = {
    "verify": cmd_verify,
    "install": cmd_install,
    "uninstall": cmd_uninstall,
    "restore": cmd_restore,
    "status": cmd_status,
}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hermes_lark_streaming", add_help=True)
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("--root", type=Path, default=None, help="Hermes code root (default: auto-detect)")
    parser.add_argument("--feishu-root", type=Path, default=None,
                        help="Extracted Feishu platform plugin root; auto-detection prefers the bundled adapter")
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    engine = _engine(args.root, args.feishu_root)
    if engine is None:
        return 1
    return _HANDLERS[args.command](engine)
