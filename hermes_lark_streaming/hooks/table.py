"""The single declarative table of Hermes injection points.

Anchors are tried in order; the first locator with exactly one hit wins, more than one hit fails closed.
Marker names (``# HERMES_LARK_<NAME>_BEGIN/END``) are unchanged from 0.x so old installs are removable.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from . import snippets
from .locators import AfterAssign, AfterBackgroundText, AfterStopCommand, Before, BeforeInFunc, FuncBody, Locator

MARKER_PREFIX = "HERMES_LARK"

GATEWAY_INBOUND = "gateway/run_inbound.py"
GATEWAY_TURN = "gateway/run_turn.py"
GATEWAY_RUNNER = "gateway/run_turn_runner.py"
GATEWAY_PROGRESS = "gateway/run_turn_progress.py"  # progress_callback became a method here (Hermes 0.22.1+)
GATEWAY_BUSY = "gateway/run_busy.py"
CRON_DELIVERY = "cron/scheduler_delivery.py"
FEISHU_ADAPTER = "plugins/platforms/feishu/adapter.py"
LAYOUT_PROBE = GATEWAY_RUNNER


@dataclass(frozen=True)
class Injection:
    name: str
    file: str
    anchors: tuple[Locator, ...]
    snippet: Callable[[], list[str]]
    bridge: tuple[str, ...]
    optional: bool = False
    moved_to: str | None = None

    @property
    def begin(self) -> str:
        return f"# {MARKER_PREFIX}_{self.name}_BEGIN"

    @property
    def end(self) -> str:
        return f"# {MARKER_PREFIX}_{self.name}_END"


INJECTIONS: tuple[Injection, ...] = (
    Injection(
        "NORMALIZE",
        GATEWAY_INBOUND,
        (Before("_paused_notice = self._hm_estop_gate("),),
        snippets.normalize,
        ("on_feishu_normalize",),
    ),
    Injection(
        "START",
        GATEWAY_TURN,
        (
            Before("history, message_text = prepared.history, prepared.message_text"),
            FuncBody("_handle_message_with_agent"),
        ),
        snippets.start,
        ("on_message_started",),
    ),
    Injection(
        "COMPLETE",
        GATEWAY_TURN,
        (
            Before("return await self._deliver_turn_response_then_limit_offer("),
            Before("return await self._hmwa_deliver_turn_response("),
        ),
        snippets.complete,
        ("on_message_aborted", "on_message_completed_wait", "on_message_needs_text_fallback"),
    ),
    Injection(
        "ABORT",
        GATEWAY_TURN,
        (
            # The handler's finally also runs for public_error_reply and cancellation.
            Before("# Restore session context variables to their pre-handler state"),
            Before("self._hmwa_discard_stale_result(source,"),
        ),
        snippets.abort,
        ("on_message_aborted",),
    ),
    Injection("STOP", GATEWAY_BUSY, (AfterStopCommand(),), snippets.stop, ("on_session_aborted",)),
    Injection(
        "FOLD",
        GATEWAY_BUSY,
        (FuncBody("_fold_into_running_turn"),),
        snippets.fold,
        ("on_turn_folded",),
    ),
    Injection(
        "TOOL",
        GATEWAY_PROGRESS,
        (FuncBody("progress_callback"),),
        snippets.tool,
        ("on_tool_updated", "on_subagent_event"),
    ),
    Injection("ANSWER", GATEWAY_RUNNER, (FuncBody("stream_delta_cb"),), snippets.answer, ("on_answer_delta",)),
    Injection(
        "THINKING",
        GATEWAY_RUNNER,
        (FuncBody("interim_assistant_cb"),),
        snippets.thinking,
        ("on_thinking_delta",),
    ),
    Injection(
        "REASONING",
        GATEWAY_RUNNER,
        (AfterAssign("agent.reasoning_config"),),
        snippets.reasoning,
        ("on_reasoning_delta",),
    ),
    Injection(
        "BACKGROUND_REVIEW",
        GATEWAY_RUNNER,
        (AfterAssign("agent.background_review_callback"),),
        snippets.background_review,
        ("on_background_review_message",),
    ),
    Injection(
        "CLARIFY",
        GATEWAY_RUNNER,
        (AfterAssign("agent.clarify_callback"),),
        snippets.clarify,
        ("on_clarify_enter", "on_clarify_exit"),
    ),
    Injection(
        "APPROVAL",
        GATEWAY_RUNNER,
        (FuncBody("_approval_notify_sync"),),
        snippets.approval,
        ("on_approval_enter",),
    ),
    Injection(
        "FOLLOWUP_COMPLETE",
        GATEWAY_TURN,
        (Before("if first_response:"), Before('if not result.get("interrupted"):')),
        snippets.followup_complete,
        ("on_queued_followup_boundary",),
    ),
    Injection(
        "INTERRUPT",
        GATEWAY_TURN,
        (Before("followup_result = await self._run_agent("), Before("# Restart the typing indicator;")),
        snippets.interrupt,
        ("on_message_interrupted", "on_message_aborted", "on_message_started"),
    ),
    Injection(
        "FOLLOWUP_RESULT",
        GATEWAY_TURN,
        (Before("_preserve_queued_followup_history_offset(result, followup_result)"),),
        snippets.followup_result,
        ("on_queued_followup_result",),
    ),
    Injection(
        "BG_DELIVER",
        GATEWAY_TURN,
        (AfterBackgroundText(),),
        snippets.bg_deliver,
        ("on_background_deliver",),
        moved_to="gateway/run_background.py",
    ),
    Injection(
        "CRON_DELIVER",
        CRON_DELIVERY,
        (Before("target_errors: list = []"),),
        snippets.cron_deliver,
        ("on_cron_deliver",),
        optional=True,
    ),
    # Hermes' own plain notices (busy acks, memory recall, process receipts) become lines in the running card
    Injection(
        "OUTBOUND_SEND",
        FEISHU_ADAPTER,
        (FuncBody("send"),),
        snippets.outbound_send,
        ("on_outbound_text",),
        optional=True,
    ),
    Injection(
        "OUTBOUND_EDIT",
        FEISHU_ADAPTER,
        (FuncBody("edit_message"),),
        snippets.outbound_edit,
        ("on_outbound_edit",),
        optional=True,
    ),
    Injection(
        "OUTBOUND_DELETE",
        FEISHU_ADAPTER,
        (FuncBody("delete_message"),),
        snippets.outbound_delete,
        ("on_outbound_delete",),
        optional=True,
    ),
    Injection(
        "SKILLS_INDEX",
        "agent/prompt_builder.py",
        (FuncBody("_render_skills_index"),),
        snippets.skills_index,
        ("compat.skills_index.compact_categories_for",),
        optional=True,
    ),
    Injection(
        "NESTED_RESET",
        "agent/agent_runtime_helpers.py",
        (
            BeforeInFunc(
                "extract_api_error_context",
                'if "reset_at" not in context and isinstance(payload, dict) '
                'and ("reset_at" in payload or "resets_at" in payload):',
            ),
            BeforeInFunc("extract_api_error_context", "return context"),
        ),
        snippets.nested_reset,
        ("compat.nested_reset.apply_nested_reset",),
        optional=True,
    ),
)

INJECTION_NAMES = tuple(i.name for i in INJECTIONS)
