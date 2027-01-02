from __future__ import annotations

import sys
from contextvars import ContextVar
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from hermes_lark_streaming.hooks import native
from hermes_lark_streaming.metrics import metrics


class Context:
    def __init__(self) -> None:
        self.hooks: dict[str, Any] = {}

    def register_hook(self, name: str, callback: Any) -> None:
        self.hooks[name] = callback


def test_observers_registered_and_privacy_preserving() -> None:
    ctx = Context()
    assert native.try_register(ctx) is False
    assert tuple(ctx.hooks) == native.OBSERVER_HOOKS
    assert native.capability(ctx)["strategy"] == "native-observer+ast"
    ctx.hooks["on_stream_delta"](kind="reasoning", delta="private text")
    ctx.hooks["post_tool_call"](status="error", error_type="RuntimeError")
    ctx.hooks["on_stream_start"](surface="feishu")
    ctx.hooks["post_approval_response"](choice="DENY")
    snap = metrics.snapshot()
    assert snap["hermes.stream.delta.reasoning"] == 1 and snap["hermes.tool.failed"] == 1
    assert snap["hermes.stream.feishu_start"] == 1 and snap["hermes.approval.deny"] == 1
    assert "private" not in repr(snap)
    assert snap["hermes.native_hooks.registered"] == len(native.OBSERVER_HOOKS)


def test_native_renderer_takes_precedence_over_observers() -> None:
    renderers: list[tuple[str, object]] = []

    class WithRenderer(Context):
        def register_streaming_renderer(self, platform: str, renderer: object) -> None:
            renderers.append((platform, renderer))

    ctx = WithRenderer()
    renderer = object()
    assert native.try_register(ctx, renderer) is True
    assert renderers == [("feishu", renderer)] and ctx.hooks == {}
    assert native.capability(ctx)["strategy"] == "native-renderer"


def test_capability_without_context_is_ast_only() -> None:
    assert native.capability(None) == {"strategy": "ast", "protocol": native.PROTOCOL_METHOD, "observer_hooks": []}


def test_register_is_safe_without_hook_support() -> None:
    assert native.register(object()) is None


@pytest.mark.parametrize("by_env", [False, True])
def test_host_only_counts_events(
    by_env: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, details: Mock
) -> None:
    class RemotePluginContext(Context):
        pass

    monkeypatch.setenv("HERMES_PLUGIN_HOST_PROCESS", "1" if by_env else "0")
    ctx = Context() if by_env else RemotePluginContext()
    assert native.is_host_isolated() is by_env and native.is_host_isolated(ctx)
    controller, renderer, middleware = Mock(), Mock(), Mock()
    monkeypatch.setattr(native, "_controller", controller)
    monkeypatch.setattr(ctx, native.PROTOCOL_METHOD, renderer, raising=False)
    monkeypatch.setattr(ctx, "register_middleware", middleware, raising=False)
    with caplog.at_level("INFO", logger="hermes_lark_streaming"):
        native.register(ctx)
    assert metrics.get("hermes.plugin.host_isolated") == 1 and "plugins.isolation: host" in caplog.text
    ctx.hooks["agent_loop_stopped"](session_key="s")
    ctx.hooks["post_approval_response"](choice="deny")
    ctx.hooks["pre_api_request"]()
    assert metrics.get("hermes.agent.stopped") == metrics.get("hermes.approval.deny") == 1
    assert metrics.get("hermes.telemetry.pre_api_request") == 1
    for callback in (controller, renderer, middleware, details):
        callback.assert_not_called()


def test_local_observers_still_notify_controller(controller: Mock) -> None:
    ctx = Context()
    native.register(ctx)
    ctx.hooks["agent_loop_stopped"](session_key="s", reason="stop")
    ctx.hooks["post_approval_response"](session_key="s")
    controller.on_loop_stopped.assert_called_once_with(session_key="s", reason="stop")
    controller.on_approval_settled.assert_called_once_with(session_key="s")


def test_hook_registration_failure_is_isolated() -> None:
    class Flaky(Context):
        def register_hook(self, name: str, callback: Any) -> None:
            if name == "on_stream_end":
                raise RuntimeError("nope")
            super().register_hook(name, callback)

    ctx = Flaky()
    assert "on_stream_end" not in native.register_observers(ctx)
    assert "on_stream_start" in ctx.hooks


def test_sdk_capability_does_not_filter_context_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = SimpleNamespace(started=SimpleNamespace(name="on_stream_start"))
    monkeypatch.setitem(sys.modules, "hermes_sdk.hooks", SimpleNamespace(stream=stream))
    ctx = Context()
    native.register(ctx)
    assert tuple(ctx.hooks) == native.OBSERVER_HOOKS + native.TELEMETRY_HOOKS
    assert native.runtime_capability()["observer_hooks"] == ["on_stream_start"]
    assert native.runtime_capability()["missing"] == [n for n in native.OBSERVER_HOOKS if n != "on_stream_start"]


def test_runtime_capability_without_hermes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "hermes_sdk.hooks", None)
    assert native.runtime_capability()["available"] is False


@pytest.fixture
def details(monkeypatch: pytest.MonkeyPatch) -> Mock:
    module = ModuleType("hermes_lark_streaming.session")
    observe = Mock()
    module.observe = observe  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "hermes_lark_streaming.session", module)
    monkeypatch.setattr(sys.modules["hermes_lark_streaming"], "session", module, raising=False)
    return observe


def test_telemetry_hooks_forward_to_session_with_bound_key(details: Mock) -> None:
    ctx = Context()
    native.register_telemetry(ctx)
    assert set(ctx.hooks) == set(native.TELEMETRY_HOOKS)
    var: ContextVar[str] = ContextVar("HERMES_SESSION_KEY")
    token = var.set("agent:main:feishu:dm:oc_1")
    try:
        ctx.hooks["pre_api_request"](platform="feishu", model="m")
    finally:
        var.reset(token)
    details.assert_called_once_with(
        "pre_api_request", {"platform": "feishu", "model": "m"}, session_key="agent:main:feishu:dm:oc_1"
    )


def test_ambiguous_session_context_forwards_none(details: Mock) -> None:
    a, b = ContextVar[str]("HERMES_SESSION_KEY"), ContextVar[str]("approval_session_key")
    ta, tb = a.set("one"), b.set("two")
    try:
        native.observe_telemetry("post_api_request", {"platform": "feishu"})
    finally:
        a.reset(ta)
        b.reset(tb)
    assert details.call_args.kwargs["session_key"] is None and metrics.get("telemetry.skip.context") == 1


def test_missing_session_is_tolerated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "hermes_lark_streaming.session", None)
    native.observe_telemetry("pre_api_request", {})  # must not raise


def test_session_without_observe_is_tolerated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "hermes_lark_streaming.session", ModuleType("hermes_lark_streaming.session"))
    monkeypatch.setattr(
        sys.modules["hermes_lark_streaming"], "session", sys.modules["hermes_lark_streaming.session"], raising=False
    )
    native.observe_telemetry("pre_api_request", {})


def test_execution_observer_is_transparent_on_observer_failure(details: Mock) -> None:
    error = RuntimeError("provider failure")
    details.side_effect = ValueError("observer bug")
    ok = Mock(return_value=object())
    assert native.execution_observer(next_call=ok, platform="feishu") is ok.return_value
    ok.assert_called_once_with()
    failing = Mock(side_effect=error)
    with pytest.raises(RuntimeError) as caught:
        native.execution_observer(next_call=failing, platform="feishu")
    assert caught.value is error
    failing.assert_called_once_with()


def test_execution_registration_uses_context() -> None:
    ctx = SimpleNamespace(register_middleware=Mock())
    assert not native.register_execution(object())
    assert native.register_execution(ctx)
    ctx.register_middleware.assert_called_once_with("llm_execution", native.execution_observer)
    ctx.register_middleware.side_effect = ValueError("unsupported")
    assert not native.register_execution(ctx)


def test_execution_forwards_complete_provider_payload(details: Mock) -> None:
    payload = {"base_url": "https://example.org/provider/v1", "request": {"model": "m", "max_tokens": 128}}
    native.execution_observer(next_call=lambda: None, **payload)
    details.assert_called_once_with("llm_execution", payload, session_key=None)


def test_native_renderer_adapter_delegates(controller: Mock) -> None:
    renderer = native.NativeStreamingRenderer()
    controller.on_answer.return_value = True
    assert renderer.on_answer(message_id="m", text="t") is True
    controller.on_answer.assert_called_once_with(message_id="m", text="t")
