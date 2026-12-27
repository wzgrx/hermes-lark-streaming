"""Runtime compatibility hooks and helpers for reversible source injections."""

from __future__ import annotations

import logging

from . import error_classification, log_safety

_logger = logging.getLogger("hermes_lark_streaming")


def register(ctx: object) -> None:
    """Install every compat behaviour; a failure in one never blocks the others or the gateway."""
    for name, install in (
        ("log_safety", log_safety.install),
        ("error_classification", lambda: error_classification.register(ctx)),
    ):
        try:
            install()
        except Exception:
            _logger.warning("compat %s not installed", name, exc_info=True)
