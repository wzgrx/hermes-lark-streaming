"""OpenDesign (the AMR gateway) names its quota reset under ``error.details.reset_at``.

Hermes reads ``reset_at`` only at the top of the error body, so an exhausted OpenDesign plan looked like a
reset-less 402: the credential was benched for the default hour and the primary cooldown fell back to the
60 s → 4 h exponential walk, retrying a plan that would not reopen for hours. With the nested value lifted
into the error context, both wait exactly until the provider's reset.
"""

from __future__ import annotations

import math
import time
from datetime import datetime
from typing import Any


def nested_reset(error: Any) -> str | float | None:
    """``error.details.reset_at`` (or ``details.resets_at``) of an OpenAI-SDK-shaped error, else ``None``."""
    body = getattr(error, "body", None)
    if not isinstance(body, dict):
        return None
    payload = body.get("error") if isinstance(body.get("error"), dict) else body
    details = payload.get("details") if isinstance(payload, dict) else None
    if not isinstance(details, dict):
        return None
    for key in ("reset_at", "resets_at"):
        value = details.get(key)
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            continue
        try:
            instant = float(value)
        except ValueError:
            if not isinstance(value, str):
                continue
            try:
                instant = datetime.fromisoformat(value.strip()).timestamp()
            except (ValueError, OSError, OverflowError):
                continue
        except OverflowError:
            continue
        else:
            if instant >= 1_000_000_000_000:
                instant /= 1000
            value = instant
        if math.isfinite(instant) and instant > 0 and instant > time.time():
            return value
    return None


def apply_nested_reset(context: Any, error: Any) -> Any:
    if isinstance(context, dict) and "reset_at" not in context:
        reset = nested_reset(error)
        if reset is not None:
            context["reset_at"] = reset
    return context
