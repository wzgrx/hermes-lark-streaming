from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import yaml

from hermes_lark_streaming import compat
from hermes_lark_streaming.compat import error_classification, log_safety, nested_reset, skills_index
from hermes_lark_streaming.config import ConfigSource
from hermes_lark_streaming.details.collector import with_pool_windows


def test_websocket_secrets_are_redacted_once():
    logger = logging.getLogger(log_safety.LOGGER_NAME)
    for f in [f for f in logger.filters if isinstance(f, log_safety.RedactWebsocketSecrets)]:
        logger.removeFilter(f)
    assert log_safety.install() is True and log_safety.install() is False
    url = "wss://x/ws?device_id=1&access_key=AK&ticket=T&token=***secret"
    record = logging.LogRecord("Lark", logging.INFO, "", 0, "connected to %s", (url,), None)
    assert log_safety.RedactWebsocketSecrets().filter(record)
    masked = "connected to wss://x/ws?device_id=***&access_key=***&ticket=***&token=***"
    assert record.getMessage() == masked
    assert log_safety.RedactWebsocketSecrets().filter(record) and record.getMessage() == masked
    assert log_safety._SECRET_QUERY.search(masked) is None


def test_opencode_go_plan_wall_rotates_then_falls_back():
    out = error_classification.classify(
        provider="opencode-go", status_code=403, error_message="Active OpenCode Go subscription is required")
    assert out["reason"] == "billing" and out["should_rotate_credential"] and out["should_fallback"]
    assert error_classification.classify(provider="opencode-go", status_code=403, error_message="forbidden") is None
    assert error_classification.classify(provider="other", status_code=403,
                                         error_message="active opencode go subscription is required") is None
    assert error_classification.classify(provider="opencode-go", status_code=429,
                                         error_message="active opencode go subscription is required") is None


def test_hook_registration_uses_context():
    ctx = SimpleNamespace(register_hook=Mock())
    assert error_classification.register(ctx)
    ctx.register_hook.assert_called_once_with(error_classification.HOOK, error_classification.classify)
    assert not error_classification.register(object())


def test_names_only_forces_every_category_compact(tmp_path):
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"skills": {"index_mode": "names_only"}}))
    src = ConfigSource(tmp_path)
    categories = {"dev/tools": [], "dev/test": [], "writing": []}
    compact = skills_index.compact_categories_for(categories, None, src)
    assert isinstance(compact, frozenset) and compact == {"dev", "writing"}
    assert skills_index.compact_categories_for({}, compact, src) is compact


def test_default_mode_preserves_compact_categories(tmp_path):
    compact = {"existing"}
    assert skills_index.compact_categories_for({"dev": []}, compact, ConfigSource(tmp_path)) is compact


def test_register_isolates_failures(monkeypatch):
    monkeypatch.setattr(log_safety, "install", Mock(side_effect=RuntimeError("boom")))
    ctx = SimpleNamespace(register_hook=Mock())
    compat.register(ctx)
    ctx.register_hook.assert_called_once_with(error_classification.HOOK, error_classification.classify)


def test_normal_websocket_close_is_not_logged():
    f = log_safety.RedactWebsocketSecrets()

    def record(msg: str) -> logging.LogRecord:
        return logging.LogRecord("Lark", logging.ERROR, "", 0, msg, (), None)

    assert f.filter(record("receive message loop exit, err: received 1000 (OK); then sent 1000 (OK)")) is False
    assert f.filter(record("receive message loop exit, err: ConnectionClosedOK")) is False
    assert f.filter(record("receive message loop exit, err: 1006 abnormal closure")) is True
    assert f.filter(record("something else")) is True


def test_opendesign_nested_reset_reaches_the_error_context(monkeypatch) -> None:
    monkeypatch.setattr(nested_reset.time, "time", lambda: 1_700_000_000)
    body = {"error": {"code": "insufficient_balance", "details": {"coding_plan_exhausted": True,
                                                                  "reset_at": "2026-10-15T11:19:43Z"}}}
    context = {"reason": "insufficient_balance"}
    assert nested_reset.apply_nested_reset(context, SimpleNamespace(body=body)) is context
    assert context == {"reason": "insufficient_balance", "reset_at": "2026-10-15T11:19:43Z"}
    error = SimpleNamespace(body={"details": {"resets_at": 1_800_000_000_000}})
    assert nested_reset.apply_nested_reset(context, error)["reset_at"] == "2026-10-15T11:19:43Z"
    assert nested_reset.apply_nested_reset({}, error) == {"reset_at": 1_800_000_000}
    assert nested_reset.apply_nested_reset(None, error) is None
    assert nested_reset.apply_nested_reset({}, SimpleNamespace(body={"error": {}})) == {}
    for value in (True, -1, 123, 1_700_000_000, 1_699_999_999_000, "2000-01-01T00:00Z", "bad", "nan", float("inf")):
        assert nested_reset.apply_nested_reset({}, SimpleNamespace(body={"details": {"reset_at": value}})) == {}
    error.body["details"] = {"reset_at": "bad", "resets_at": "1800000000"}
    assert nested_reset.nested_reset(error) == 1_800_000_000


def test_pool_windows_only_follow_matching_credentials(tmp_path: Path) -> None:
    row = {"provider": "opendesign", "reason": "runtime_key_no_quota"}
    rows = [
        {**row, "id": "a", "label": "shared"}, {**row, "id": "b", "label": "shared"},
        {**row, "email": "user@example.org"}, {**row, "label": "OD"}, row, {**row, "account_id": "c"},
    ]
    wall = {"last_status": "exhausted", "last_error_code": 402, "last_error_reset_at": 4_000_000_000}
    entries = [
        {**wall, "id": "c", "last_error_code": 429},
        {"id": "a", "label": "shared"}, {**wall, "credential_id": "b", "label": "shared"},
        {**wall, "email": "User@example.org", "last_error_reset_at": 4_000_000_100},
        {**wall, "label": "OD"}, wall,
    ]
    (tmp_path / "auth.json").write_text(json.dumps({"credential_pool": {"opendesign": entries}}))
    out = with_pool_windows({"accounts": rows}, tmp_path)["accounts"]
    assert out[0] is rows[0] and out[4] is row and out[5] is rows[5]
    assert [r["windows"][0]["reset_at"] for r in out[1:4]] == [
        datetime.fromtimestamp(t, UTC).isoformat() for t in (4_000_000_000, 4_000_000_100, 4_000_000_000)
    ]


def test_go_upstream_throttle_retries_the_same_key() -> None:
    upstream = error_classification.classify(
        provider="opencode-go", status_code=429, error_type="server_error",
        error_message="Upstream request failed: Rate limit exceeded. Please try again later.")
    assert upstream is not None and upstream["reason"] == "overloaded"
    assert upstream["should_rotate_credential"] is False and upstream["retryable"] is True
    plan_wall = error_classification.classify(provider="opencode-go", status_code=429,
                                              error_type="GoUsageLimitError", error_message="Go usage limit exceeded")
    assert plan_wall is None  # a real plan wall keeps Hermes' own rotation
    assert error_classification.classify(provider="other", status_code=429,
                                         error_message="Upstream request failed: Rate limit exceeded") is None
