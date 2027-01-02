"""Which key of a provider's credential pool served a turn, from the pool state Hermes persists.

Hermes rotates between the keys of one provider (``credential_pool`` in ``auth.json``) without telling
hooks which key a request used, so the footer could only say "Go". The persisted state is enough: a
``fill_first`` pool serves from the first entry that is not cooling down, and an entry benched during
the turn was tried first. Read-only; secrets are never read into memory beyond the JSON parse.
"""

from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any

_EXHAUSTED_TTL_SEC = 3600.0  # Hermes' default bench when a 429 names no reset time
_CACHE: dict[Path, tuple[float, dict[str, Any]]] = {}


def _pool(home: Path) -> dict[str, Any]:
    path = home / "auth.json"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    cached = _CACHE.get(path)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    pool = data.get("credential_pool") if isinstance(data, dict) else None
    pool = pool if isinstance(pool, dict) else {}
    _CACHE[path] = (mtime, pool)
    return pool


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _label(entry: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    """The configured account label for an entry: env-sourced entries are named after their variable."""
    source = str(entry.get("source") or "")
    if source.startswith("env:"):
        env = source[4:]
        for row in rows:
            if row.get("key_env") == env and row.get("label"):
                return str(row["label"])
    label = str(entry.get("label") or "").strip()
    return "" if not label or label.isupper() else label[:24]  # a bare env name says nothing


Bench = tuple[float | None, bool]  # (back at, the plan ran out rather than a momentary rate limit)
_QUOTA_HINTS = ("usagelimit", "usage limit", "quota", "insufficient", "billing", "exhausted", "plan")


def _entry_bench(entry: dict[str, Any], now: float) -> Bench | None:
    if entry.get("last_status") != "exhausted":
        return None
    until = _number(entry.get("last_error_reset_at"))
    if until is None:
        at = _number(entry.get("last_status_at"))
        until = at + _EXHAUSTED_TTL_SEC if at is not None else None
    if until is not None and (not math.isfinite(until) or until <= now):
        return None
    text = " ".join(str(entry.get(k) or "") for k in ("last_error_reason", "last_error_message")).lower()
    return until, entry.get("last_error_code") == 402 or any(h in text for h in _QUOTA_HINTS)


def bench_until(home: Path, provider: str, label: str, rows: list[dict[str, Any]]) -> float | None:
    """When the key shown as ``label`` comes back, if it is cooling down now."""
    info = bench_info(home, provider, label, rows)
    return info[0] if info is not None else None


def bench_info(home: Path, provider: str, label: str, rows: list[dict[str, Any]]) -> Bench | None:
    """``(back at, quota)`` for a key cooling down now: ``quota`` when the provider said the plan ran out
    (not a momentary rate limit), so the card can tell "额度用完" from "被限流"."""
    now = time.time()
    for entry in _pool(home).get(provider) or []:
        if not isinstance(entry, dict) or _label(entry, rows) != label:
            continue
        if (info := _entry_bench(entry, now)) is not None:
            return info
    return None


def pool_status(home: Path, provider: str, rows: list[dict[str, Any]]) -> list[tuple[str, Bench | None]]:
    """Every key of a provider's pool in serving order, with ``bench_info`` for a key cooling down."""
    entries = sorted((e for e in _pool(home).get(provider) or [] if isinstance(e, dict)),
                     key=lambda e: _number(e.get("priority")) or 0.0)
    out = []
    now = time.time()
    for entry in entries:
        label = _label(entry, rows)
        if label:
            out.append((label, _entry_bench(entry, now)))
    return out


def _identifiers(row: dict[str, Any], *, labels: bool = False) -> set[str]:
    fields = ("credential_id", "account_id", "id", "email")
    return {
        str(value).strip().casefold()
        for key in ((*fields, "label") if labels else fields)
        if isinstance(value := row.get(key), (str, int)) and not isinstance(value, bool) and str(value).strip()
    }


def _match(row: dict[str, Any], candidates: list[dict[str, Any]]) -> int | None:
    """Prefer IDs and email over display labels. A shared identifier alone is ambiguous."""
    for labels in (False, True):
        ids = _identifiers(row, labels=labels)
        matches = [i for i, other in enumerate(candidates) if ids & _identifiers(other, labels=labels)]
        if matches:
            return matches[0] if len(matches) == 1 else None
    return None


def pool_resets(home: Path, provider: str, rows: list[Any]) -> dict[int, float]:
    """Quota resets by row index. Include healthy credentials when checking for ambiguous matches."""
    indices = [
        i for i, row in enumerate(rows) if isinstance(row, dict) and row.get("provider", provider) == provider
    ]
    accounts = [rows[i] for i in indices]
    entries = [e for e in _pool(home).get(provider) or [] if isinstance(e, dict)]
    now = time.time()
    resets: dict[int, float] = {}
    for i, row in enumerate(accounts):
        j = _match(row, entries)
        if len(accounts) == len(entries) == 1 and (not _identifiers(row) or not _identifiers(entries[0])):
            j = 0  # Legacy single-key snapshots can use unrelated display labels.
        elif j is None or _match(entries[j], accounts) != i:
            continue
        info = _entry_bench(entries[j], now)
        if info is not None and info[1] and info[0] is not None:
            resets[indices[i]] = info[0]
    return resets


def pool_route(home: Path, provider: str, since: float, rows: list[dict[str, Any]]) -> list[str]:
    """Labels of the keys this turn went through, oldest first: those benched since ``since``, then the
    one serving now. Empty when the provider has no multi-key pool or the labels are unknown."""
    entries = [e for e in _pool(home).get(provider) or [] if isinstance(e, dict)]
    if len(entries) < 2:
        return []
    entries.sort(key=lambda e: _number(e.get("priority")) or 0.0)
    now = time.time()
    route = [e for e in entries if _entry_bench(e, now) and (_number(e.get("last_status_at")) or 0.0) >= since]
    active = next((e for e in entries if _entry_bench(e, now) is None), None)
    if active is not None:
        route.append(active)
    labels = [_label(e, rows) for e in route]
    return labels if labels and all(labels) else []
