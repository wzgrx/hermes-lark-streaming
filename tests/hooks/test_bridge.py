"""Bridge functions: forward to the controller, never raise, honour a disabled controller."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from hermes_lark_streaming.hooks import bridge


def test_sync_calls_forward_keyword_arguments(controller: MagicMock) -> None:
    bridge.on_message_started(message_id="m", chat_id="c", anchor_id="a", session_key="s")
    controller.on_message_started.assert_called_once_with(
        message_id="m", chat_id="c", anchor_id="a", session_key="s", text=""
    )
    controller.on_thinking.return_value = True
    controller.on_reasoning.return_value = False
    controller.on_answer.return_value = True
    assert bridge.on_thinking_delta(message_id="m", text="t") is True
    assert bridge.on_reasoning_delta(message_id="m", text="t") is False
    assert bridge.on_answer_delta(message_id="m", text="t") is True
    bridge.on_message_aborted(message_id="m")
    controller.on_aborted.assert_called_once_with(message_id="m")
    bridge.on_message_interrupted(message_id="old", new_message_id="new", chat_id="c", anchor_id="a", session_key="s")
    controller.on_interrupted.assert_called_once_with(
        old_message_id="old", new_message_id="new", chat_id="c", anchor_id="a", session_key="s"
    )
    bridge.on_approval_enter(message_id="m")
    bridge.on_clarify_enter(message_id="m", chat_id="c", session_key="s")
    bridge.on_clarify_exit(message_id="m", chat_id="c", session_key="s")
    controller.on_approval_enter.assert_called_once_with(message_id="m")
    controller.on_clarify_enter.assert_called_once_with(message_id="m", chat_id="c", session_key="s")
    controller.on_clarify_exit.assert_called_once_with(message_id="m", chat_id="c", session_key="s")


def test_background_review_and_text_fallback(controller: MagicMock) -> None:
    sender = MagicMock()
    controller.defer_background_review.return_value = True
    controller.consume_text_fallback.return_value = True
    assert bridge.on_background_review_message(message_id="m", text="t", sender=sender) is True
    controller.defer_background_review.assert_called_once_with(message_id="m", text="t", sender=sender)
    assert bridge.on_message_needs_text_fallback(message_id="m") is True
    controller.consume_text_fallback.assert_called_once_with("m")


@pytest.mark.asyncio
async def test_async_calls_forward(controller: MagicMock) -> None:
    controller.on_completed_wait = AsyncMock(return_value=True)
    controller.on_session_aborted = AsyncMock(return_value=True)
    controller.on_background_deliver = AsyncMock(return_value=True)
    assert await bridge.on_message_completed_wait(message_id="m", answer="a", tokens={"x": 1}) is True
    assert controller.on_completed_wait.await_args.kwargs == {
        "message_id": "m", "answer": "a", "is_error": False, "duration": 0.0, "model": "",
        "tokens": {"x": 1}, "context": None, "deliver_all_media": False, "completed": True,
        "partial": False, "answer_kept": True, "answer_text": None, "runtime_reply": False,
        "output_capped": False, "error": None, "outcome_out": {},
    }  # fmt: skip
    assert await bridge.on_session_aborted(session_key="k") is True
    controller.on_session_aborted.assert_awaited_once_with(session_key="k")
    assert await bridge.on_background_deliver(chat_id="c", preview="p", content="x", reply_to_message_id="r") is True
    controller.on_background_deliver.assert_awaited_once_with(
        chat_id="c", preview="p", content="x", reply_to_message_id="r"
    )


def test_disabled_controller_returns_defaults_without_forwarding(controller: MagicMock) -> None:
    controller.enabled = False
    assert bridge.on_answer_delta(message_id="m", text="t") is False
    assert bridge.on_cron_deliver(chat_id="c", content="x", loop=MagicMock()) is False
    assert bridge.on_message_started(message_id="m", chat_id="c") is None
    controller.on_answer.assert_not_called()
    controller.on_cron_deliver.assert_not_called()


@pytest.mark.asyncio
async def test_disabled_controller_async_defaults(controller: MagicMock) -> None:
    controller.enabled = False
    assert await bridge.on_message_completed_wait(message_id="m") is False
    assert await bridge.on_session_aborted(session_key="k") is False
    assert await bridge.on_background_deliver(chat_id="c", preview="p", content="x") is False


def test_missing_controller_is_treated_as_disabled(monkeypatch: pytest.MonkeyPatch, controller: MagicMock) -> None:
    import sys

    monkeypatch.setattr(sys.modules["hermes_lark_streaming.session"], "get_controller", lambda: None, raising=False)
    assert bridge.on_answer_delta(message_id="m", text="t") is False


def test_controller_exceptions_never_reach_hermes(controller: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
    for name in ("on_answer", "on_message_started", "on_cron_deliver", "on_tool_update"):
        getattr(controller, name).side_effect = RuntimeError("boom")
    with caplog.at_level(logging.DEBUG, logger="hermes_lark_streaming"):
        assert bridge.on_answer_delta(message_id="m", text="t") is False
        assert bridge.on_message_started(message_id="m", chat_id="c") is None
        assert bridge.on_cron_deliver(chat_id="c", content="x") is False
        assert bridge.on_tool_updated(message_id="m", tool_name="t", status="started") is False
    assert any("on_cron_deliver error" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_async_controller_exceptions_never_reach_hermes(controller: MagicMock) -> None:
    controller.on_completed_wait = AsyncMock(side_effect=RuntimeError("boom"))
    controller.on_session_aborted = AsyncMock(side_effect=RuntimeError("boom"))
    assert await bridge.on_message_completed_wait(message_id="m") is False
    assert await bridge.on_session_aborted(session_key="k") is False


def test_session_import_failure_is_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "hermes_lark_streaming.session", None)  # import raises ImportError
    assert bridge.on_answer_delta(message_id="m", text="t") is False


def test_cron_deliver_forwards_all_arguments(controller: MagicMock) -> None:
    loop = MagicMock()
    controller.on_cron_deliver.return_value = {"message_id": "om"}
    result = bridge.on_cron_deliver(chat_id="c1", content="hello", loop=loop, task_name="t", run_time="r", job_id="j")
    assert result == {"message_id": "om"}
    controller.on_cron_deliver.assert_called_once_with(
        chat_id="c1", content="hello", loop=loop, task_name="t", run_time="r", job_id="j", media_files=None,
        execution_id="", for_failure=False, last_run_at=None, started_at=None,
    )


async def test_legacy_controller_signatures(controller: MagicMock) -> None:
    async def complete(*, completed: bool, is_error: bool) -> bool:
        return completed and is_error

    controller.on_completed_wait = complete
    assert await bridge.on_message_completed_wait(message_id="m", completed=None, error="cut", outcome_out={})
    controller.on_cron_deliver = lambda *, execution_id: {"message_id": execution_id}
    assert bridge.on_cron_deliver(chat_id="c", content="x", execution_id="e", for_failure=True) == {
        "message_id": "e:failure"
    }


def test_tool_update_normalizes_terminal_failure(controller: MagicMock) -> None:
    controller.on_tool_update.return_value = True
    assert bridge.on_tool_updated(
        message_id="m", tool_name="terminal", status="completed", detail="ls",
        result='{"exit_code": 2, "stderr": "token=abc123 nope"}',
    )  # fmt: skip
    kwargs = controller.on_tool_update.call_args.kwargs
    assert kwargs["status"] == "error" and "Exit code 2" in kwargs["detail"] and "abc123" not in kwargs["detail"]


def test_tool_start_detail_is_untouched(controller: MagicMock) -> None:
    bridge.on_tool_updated(message_id="m", tool_name="terminal", status="started", detail="ls -la")
    assert controller.on_tool_update.call_args.kwargs["status"] == "started"
    assert controller.on_tool_update.call_args.kwargs["detail"] == "ls -la"


class TestFollowupBoundary:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "receipt, delivered",
        [({}, False), ({"media_delivered": False}, False),
         ({"media_delivered": 1}, False), ({"media_delivered": True}, True)],
    )
    async def test_legacy_media_receipt(self, controller: MagicMock, receipt: dict[str, Any], delivered: bool) -> None:
        controller.on_completed_wait = AsyncMock(return_value=True)
        media = 'MEDIA:"/tmp/my report.pdf"'
        result: dict[str, Any] = {"final_response": f"报告 {media}\n```\nMEDIA:/tmp/example.pdf\n```"}
        assert await bridge.on_queued_followup_boundary(message_id="m", result=result, outcome_out=receipt)
        assert result["media_already_delivered"] is delivered
        assert result["final_response"] == ("" if delivered else media)

    @pytest.mark.asyncio
    async def test_marks_result_when_card_sent(self, controller: MagicMock) -> None:
        controller.on_completed_wait = AsyncMock(return_value=True)
        result: dict[str, Any] = {"final_response": "ok", "model": "m", "input_tokens": 3}
        assert await bridge.on_queued_followup_boundary(message_id="msg", result=result) is True
        assert (result["response_previewed"], result["already_sent"], result["final_response"]) == (True, True, "")
        kwargs = controller.on_completed_wait.await_args.kwargs
        assert (
            kwargs["deliver_all_media"] is True and kwargs["answer"] == "ok" and kwargs["tokens"]["input_tokens"] == 3
        )

    @pytest.mark.asyncio
    async def test_consumes_text_fallback_when_card_not_sent(self, controller: MagicMock) -> None:
        controller.on_completed_wait = AsyncMock(return_value=False)
        result: dict[str, Any] = {"final_response": "plain"}
        assert await bridge.on_queued_followup_boundary(message_id="msg", result=result) is False
        controller.consume_text_fallback.assert_called_once_with("msg")
        assert "response_previewed" not in result

    @pytest.mark.asyncio
    async def test_interrupted_flag_overrides_result_dict(self, controller: MagicMock) -> None:
        controller.on_completed_wait = AsyncMock(return_value=True)
        assert (
            await bridge.on_queued_followup_boundary(message_id="m", result={"interrupted": False}, interrupted=True)
            is False
        )
        controller.on_completed_wait.assert_not_awaited()

    def test_result_hook_preserves_deepest_completion_id(self, controller: MagicMock) -> None:
        result = {"_hermes_lark_completion_id": "deep"}
        bridge.on_queued_followup_result(message_id="outer", followup_result=result)
        assert result["_hermes_lark_completion_id"] == "deep"


class TestNormalize:
    def run(self, controller: MagicMock, *, thread: Any, reply_to: Any, raw: Any, platform: str = "feishu") -> Any:
        source = SimpleNamespace(platform=SimpleNamespace(value=platform), thread_id=thread)
        event = SimpleNamespace(reply_to_message_id=reply_to, raw_message=raw, source=None)
        bridge.on_feishu_normalize(message_id="m", source=source, event=event, reply_anchor_id="a")
        return source, event

    def test_false_thread_id_on_quoted_message_is_cleared(self, controller: MagicMock) -> None:
        source, event = self.run(controller, thread="t1", reply_to="parent", raw={"event": {"message": {}}})
        assert source.thread_id is None and event.source is source

    def test_real_thread_id_is_kept(self, controller: MagicMock) -> None:
        source, _ = self.run(
            controller, thread="t1", reply_to="parent", raw={"event": {"message": {"thread_id": "t1"}}}
        )
        assert source.thread_id == "t1"

    def test_object_shaped_raw_message(self, controller: MagicMock) -> None:
        raw = SimpleNamespace(event=SimpleNamespace(message=SimpleNamespace(thread_id=None)))
        source, _ = self.run(controller, thread="t1", reply_to="parent", raw=raw)
        assert source.thread_id is None

    def test_not_quoted_or_other_platform_untouched(self, controller: MagicMock) -> None:
        assert self.run(controller, thread="t1", reply_to=None, raw={})[0].thread_id == "t1"
        assert self.run(controller, thread="t1", reply_to="p", raw={}, platform="telegram")[0].thread_id == "t1"


def test_hooks_of_a_generated_turn_find_its_card_by_session_key(controller: MagicMock) -> None:
    controller.synthetic_id_for.side_effect = lambda key: "synthetic-1" if key == "sk" else None
    controller.on_answer.return_value = True
    assert bridge.on_answer_delta(message_id=None, text="t", session_key="sk") is True
    controller.on_answer.assert_called_once_with(message_id="synthetic-1", text="t")
    assert bridge.on_answer_delta(message_id=None, text="t", session_key="other") is False  # nobody owns it
    assert controller.on_answer.call_count == 1


def test_card_stop_button_becomes_slash_stop(controller: MagicMock) -> None:
    from types import SimpleNamespace

    source = SimpleNamespace(platform=SimpleNamespace(value="feishu"), thread_id=None, chat_id="oc_1")
    event = SimpleNamespace(text='/card button {"lark_card": "stop"}', reply_to_message_id=None, raw_message=None)
    bridge.on_feishu_normalize(message_id="tok", source=source, event=event)
    assert event.text == "/stop"
    from enum import Enum

    class Kind(Enum):
        TEXT = "text"
        COMMAND = "command"

    controller.retry_prompt.return_value = "原来的问题"
    retry = SimpleNamespace(text='/card button {"lark_card": "retry", "turn": "om_1"}', reply_to_message_id=None,
                            raw_message=None, message_id="tok2", message_type=Kind.COMMAND)
    bridge.on_feishu_normalize(message_id="tok2", source=source, event=retry)
    assert (retry.text, retry.message_type) == ("原来的问题", Kind.TEXT)  # sent again as a plain message
    controller.retry_prompt.assert_called_once_with(turn="om_1", chat_id="oc_1", click_id="tok2")
    controller.retry_prompt.return_value = None  # unknown turn (a restart lost it): Hermes' own /retry
    lost = SimpleNamespace(text='/card button {"lark_card": "retry", "turn": "om_x"}', reply_to_message_id=None,
                           raw_message=None, message_id="tok3", message_type=Kind.COMMAND)
    bridge.on_feishu_normalize(message_id="tok3", source=source, event=lost)
    assert lost.text == "/retry"
    controller.retry_prompt.return_value = ""  # a repeat click: handled (dropped) here
    again = SimpleNamespace(text='/card button {"lark_card": "retry", "turn": "om_1"}', reply_to_message_id=None,
                            raw_message=None, message_id="tok4", message_type=Kind.COMMAND)
    assert bridge.on_feishu_normalize(message_id="tok4", source=source, event=again) is True
    stop_job = SimpleNamespace(text='/card button {"lark_card": "stopjob", "job": "j1"}', reply_to_message_id=None,
                               raw_message=None, message_id="tok5")
    assert bridge.on_feishu_normalize(message_id="tok5", source=source, event=stop_job) is True
    controller.stop_job.assert_called_once_with(job_id="j1", chat_id="oc_1")
    other = SimpleNamespace(text='/card button {"hermes_action": "approve"}', reply_to_message_id=None,
                            raw_message=None)
    bridge.on_feishu_normalize(message_id="tok", source=source, event=other)
    assert other.text.startswith("/card button")  # someone else's button is left alone
