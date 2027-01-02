"""Source text injected into Hermes, one builder per hook.

Each builder returns the block body without indentation or markers; ``engine`` wraps it. Semantics are
battle-tested against real Hermes: every guard (``_run_still_current``, ``already_streamed``,
``stream_deltas_enabled``, ``locals().get``) and the follow-up/completion-id carrying must stay verbatim.
Injected code calls the gateway bridge or the standalone compat helpers.
"""

from __future__ import annotations

BRIDGE = "hermes_lark_streaming.hooks.bridge"


def _guard(name: str, indent: str = "") -> list[str]:
    return [
        f"{indent}except Exception:",
        f"{indent}    import logging as _lark_logging",
        f'{indent}    _lark_logging.getLogger("hermes_lark_streaming").exception("injected hook failed: {name}")',
    ]


def skills_index() -> list[str]:
    return [
        "try:",
        "    from hermes_lark_streaming.compat.skills_index import compact_categories_for",
        "    compact_categories = compact_categories_for(skills_by_category, compact_categories)",
        *_guard("skills_index"),
    ]


def nested_reset() -> list[str]:
    return [
        "try:",
        "    from hermes_lark_streaming.compat.nested_reset import apply_nested_reset",
        "    apply_nested_reset(context, error)",
        *_guard("nested_reset"),
    ]


def normalize() -> list[str]:
    return [
        "try:",
        f"    from {BRIDGE} import on_feishu_normalize",
        "    if on_feishu_normalize(",
        "        message_id=event.message_id,",
        "        source=source,",
        "        event=event,",
        "        reply_anchor_id=self._reply_anchor_for_event(event),",
        "    ):",
        "        return None  # a card button the plugin handled itself (stop a background job)",
        *_guard("normalize"),
    ]


def start() -> list[str]:
    return [
        "try:",
        "    if source.platform.value.lower() in ('feishu', 'lark'):",
        f"        from {BRIDGE} import on_message_started",
        "        _lark_anchor_id = self._reply_anchor_for_event(event)",
        "        _lark_thread = getattr(source, 'thread_id', None)",
        "        on_message_started(",
        "            message_id=event.message_id,",
        "            chat_id=source.chat_id,",
        "            anchor_id=_lark_anchor_id,",
        "            session_key=locals().get('session_key') or locals().get('_quick_key'),",
        "            text=(getattr(event, 'text', '') or '')[:8000],",
        "            **({'thread_id': _lark_thread, 'reply_in_thread': True} if _lark_thread else {}),",
        "        )",
        *_guard("start"),
    ]


def fold() -> list[str]:
    return [
        "try:",
        "    _lark_fold_platform = getattr(getattr(getattr(event, 'source', None), 'platform', None), 'value', '')",
        "    if str(_lark_fold_platform).lower() in ('feishu', 'lark'):",
        "        _lark_fold_turn = self._session_state(session_key).turn",
        "        _lark_fold_ctx = getattr(_lark_fold_turn, 'ctx', None)",
        "        if _lark_fold_turn.agent is running_agent and _lark_fold_ctx is not None:",
        f"            from {BRIDGE} import on_turn_folded",
        "            on_turn_folded(",
        "                message_id=_lark_fold_ctx.event_message_id,",
        "                new_message_id=getattr(event, 'message_id', None),",
        "                anchor_id=self._reply_anchor_for_event(event),",
        "                text=getattr(event, 'text', '') or '',",
        "                session_key=session_key,",
        "            )",
        *_guard("fold"),
    ]


def complete() -> list[str]:
    return [
        "try:",
        f"    from {BRIDGE} import (",
        "        on_message_aborted,",
        "        on_message_completed_wait,",
        "        on_message_needs_text_fallback,",
        "    )",
        "    _lark_completion_id = agent_result.get('_hermes_lark_completion_id') or event.message_id",
        "    _lark_session_key = locals().get('session_key') or locals().get('_quick_key')",
        "    _lark_silent = bool(locals().get('_intentional_silence', False)",
        "                        or getattr(event, '_notification_reply_muted', False))",
        "    _lark_already_sent = bool(agent_result.get('already_sent'))",
        "    if _lark_already_sent:",
        "        on_message_aborted(message_id=_lark_completion_id, session_key=_lark_session_key)",
        "    _lark_outcome = {}",
        "    _lark_card_sent = not _lark_already_sent and await on_message_completed_wait(",
        "        message_id=_lark_completion_id,",
        "        session_key=_lark_session_key,",
        "        answer=response,",
        "        is_error=bool(agent_result.get('failed')),",
        "        silent=_lark_silent,",
        "        partial=bool(agent_result.get('partial')),",
        "        answer_kept=agent_result.get('answer_kept'),",
        "        completed=agent_result.get('completed') is not False,",
        "        answer_text=agent_result.get('answer_text'),",
        "        runtime_reply=bool(agent_result.get('runtime_reply')),",
        "        error=agent_result.get('error'),",
        "        output_capped=bool(agent_result.get('output_capped')),",
        "        outcome_out=_lark_outcome,",
        "        duration=_turn_seconds,",
        "        model=agent_result.get('model', ''),",
        "        tokens={",
        "            'input_tokens': agent_result.get('input_tokens', 0),",
        "            'output_tokens': agent_result.get('output_tokens', 0),",
        "        },",
        "        context={",
        "            'used_tokens': agent_result.get('last_prompt_tokens', 0),",
        "            'max_tokens': agent_result.get('context_length', 0),",
        "        },",
        "    )",
        "    if _lark_outcome.get('delivery_uncertain'):",
        "        agent_result['delivery_uncertain'] = True",
        "    if _lark_card_sent:",
        "        agent_result['already_sent'] = True",
        "        _footer_line = ''",
        "        if agent_result.get('failed'):",
        "            response = ''",
        "    elif not _lark_already_sent and not _lark_silent and on_message_needs_text_fallback(",
        "            message_id=_lark_completion_id, session_key=_lark_session_key):",
        "        agent_result.pop('already_sent', None)",
        "    _lark_completion_done = True",
        *_guard("complete"),
    ]


def followup_complete() -> list[str]:
    return [
        "try:",
        f"    from {BRIDGE} import on_queued_followup_boundary",
        "    _lark_shaped = 'first_response' in locals()",
        "    _lark_delivery_result = locals().get('_delivery_result') if _lark_shaped else response",
        "    if not isinstance(_lark_delivery_result, dict):",
        "        _lark_delivery_result = result",
        "    _lark_turn_sk = getattr(turn_ctx, 'session_key', None)",
        "    _lark_raw = result if _lark_delivery_result is not result and isinstance(result, dict) else None",
        "    if _lark_shaped and locals().get('_silent', False):",
        "        await on_queued_followup_boundary(",
        "            message_id=turn_ctx.event_message_id, result=_lark_delivery_result,",
        "            interrupted=bool(result.get('interrupted')), silent=True,",
        "            session_key=_lark_turn_sk,",
        "        )",
        "    elif not _lark_shaped or first_response:",
        "        _lark_outcome = {}",
        "        if await on_queued_followup_boundary(",
        "            message_id=turn_ctx.event_message_id, result=_lark_delivery_result,",
        "            interrupted=bool(result.get('interrupted')),",
        "            answer=first_response if _lark_shaped else None,",
        "            session_key=_lark_turn_sk, raw_result=_lark_raw, outcome_out=_lark_outcome,",
        "        ):",
        "            result['response_previewed'] = True",
        "            result['already_sent'] = True",
        "            if _lark_shaped:",
        "                _lark_media = bool(locals().get('_deliver_media', not _lark_delivery_result.get('failed')))",
        "                result['media_already_delivered'] = (",
        "                    _lark_media and _lark_outcome.get('media_delivered') is True",
        "                )",
        "                if result['media_already_delivered'] or not _lark_media:",
        "                    first_response = ''",
        "                else:",
        "                    _already_streamed = True  # Core retries attachments only",
        "            elif _lark_delivery_result is not result:",
        "                result['media_already_delivered'] = _lark_delivery_result['media_already_delivered']",
        "                result['final_response'] = _lark_delivery_result['final_response']",
        *_guard("followup_complete"),
    ]


def followup_result() -> list[str]:
    return [
        "try:",
        f"    from {BRIDGE} import on_queued_followup_result",
        "    _lark_followup_completion_id = next_message_id or getattr(pending_event, 'message_id', None)",
        "    if _lark_followup_completion_id:",
        "        on_queued_followup_result(",
        "            message_id=_lark_followup_completion_id,",
        "            followup_result=followup_result,",
        "        )",
        *_guard("followup_result"),
    ]


def tool() -> list[str]:
    return [
        "try:",
        f"    from {BRIDGE} import on_tool_updated",
        "    try:",
        "        _lark_ctx = ctx",
        "    except NameError:",
        "        try:",
        "            _lark_ctx = self._ctx",
        "        except (NameError, AttributeError):",
        "            _lark_ctx = None",
        "    if _lark_ctx is not None:",
        "        _lark_message_id = _lark_ctx.event_message_id",
        "        _lark_run_current = _lark_ctx._run_still_current",
        "        _lark_session_key = getattr(_lark_ctx, 'session_key', None)",
        "    else:",
        "        _lark_message_id = event_message_id",
        "        _lark_run_current = _run_still_current",
        "        _lark_session_key = locals().get('session_key')",
        "    if event_type in ('subagent.start', 'subagent.tool', 'subagent.progress', 'subagent.complete',",
        "                      'subagent.thinking', 'subagent.text'):",
        # background subagents keep reporting through this callback after the parent turn ended
        f"        from {BRIDGE} import on_subagent_event",
        "        if on_subagent_event(",
        "            message_id=_lark_message_id, session_key=_lark_session_key, event_type=event_type,",
        "            tool_name=tool_name or '', preview=preview or '', details=locals().get('kwargs') or {},",
        "        ):",
        "            return",
        "    if _lark_run_current() and event_type in ('tool.started', 'tool.completed'):",
        "        if on_tool_updated(",
        "            message_id=_lark_message_id,",
        "            session_key=_lark_session_key,",
        "            tool_name=tool_name or '',",
        "            status='started' if event_type == 'tool.started' else 'completed',",
        "            detail=preview or '',",
        "            result=locals().get('kwargs', {}).get('result'),",
        "            is_error=locals().get('kwargs', {}).get('is_error'),",
        "            command=str((locals().get('args') or {}).get('command') or '')"
        " if isinstance(locals().get('args'), dict) else '',",
        "        ):",
        "            _lark_log_queue = getattr(_lark_ctx, 'log_queue', None) if _lark_ctx is not None else None",
        "            if _lark_ctx is None:",
        "                try:",
        "                    _lark_log_queue = log_queue",
        "                except NameError:",
        "                    pass",
        "            if _lark_log_queue is not None and event_type == 'tool.started' and tool_name != '_thinking':",
        "                from datetime import datetime as _lark_datetime",
        "                _lark_timestamp = _lark_datetime.now().strftime('%Y-%m-%d %H:%M:%S')",
        "                _lark_preview = f' \"{preview}\"' if preview else ''",
        "                _lark_log_queue.put(f'{_lark_timestamp}  {tool_name}:{_lark_preview}'.rstrip())",
        "            return",
        *_guard("tool"),
    ]


def answer() -> list[str]:
    return [
        "try:",
        f"    from {BRIDGE} import on_answer_delta",
        "    try:",
        "        _lark_message_id = ctx.event_message_id",
        "        _lark_run_current = ctx._run_still_current",
        "        _lark_session_key = getattr(ctx, 'session_key', None)",
        "    except NameError:",
        "        _lark_message_id = event_message_id",
        "        _lark_run_current = _run_still_current",
        "        _lark_session_key = None",
        "    if text and _lark_run_current() and on_answer_delta(",
        "            message_id=_lark_message_id, text=text, session_key=_lark_session_key):",
        "        # CardKit consumed this delta, so Hermes' native consumer was deliberately not fed.",
        "        # Mark it interim-only to suppress the core's false duplicate-send warning at turn end.",
        "        try:",
        "            _lark_native_consumer = ctx.stream_consumer_holder[0]",
        "        except (NameError, AttributeError, IndexError, TypeError):",
        "            _lark_native_consumer = None",
        "        if _lark_native_consumer is not None:",
        "            _lark_native_consumer._lark_consumed_delta = True",
        "            _lark_native_consumer.stream_deltas_enabled = False",
        "        try:",
        "            _lark_stts_consumer = stts",
        "        except NameError:",
        "            _lark_stts_consumer = None",
        "        if _lark_stts_consumer is not None:",
        "            try:",
        "                _lark_stts_consumer.on_delta(text)",
        "            except Exception:",
        "                import logging as _lark_logging",
        '                _lark_logging.getLogger("hermes_lark_streaming").exception(',
        '                    "injected hook failed: streaming_tts"',
        "                )",
        "        try:",
        "            _lark_pub = getattr(locals().get('self'), '_publish_execution', None)",
        "            if callable(_lark_pub):",
        "                _lark_pub('message.delta', {'text': text})",
        "        except Exception:",
        "            pass",
        "        return",
        *_guard("answer"),
    ]


def thinking() -> list[str]:
    return [
        "try:",
        f"    from {BRIDGE} import on_thinking_delta",
        "    try:",
        "        _lark_message_id = ctx.event_message_id",
        "        _lark_run_current = ctx._run_still_current",
        "        _lark_session_key = getattr(ctx, 'session_key', None)",
        "    except NameError:",
        "        _lark_message_id = event_message_id",
        "        _lark_run_current = _run_still_current",
        "        _lark_session_key = None",
        "    try:",
        "        _lark_native = ctx.stream_consumer_holder[0]",
        "    except (NameError, AttributeError, IndexError, TypeError):",
        "        _lark_native = None",
        "    _lark_consumed = getattr(_lark_native, '_lark_consumed_delta', False) is True",
        "    if _lark_consumed:",
        "        _lark_native._lark_consumed_delta = False",
        "    if text and _lark_run_current() and (",
        "        _lark_consumed if already_streamed else",
        "        on_thinking_delta(message_id=_lark_message_id, text=text, session_key=_lark_session_key)",
        "    ):",
        "        try:",
        "            if stts is not None:",
        "                stts.on_delta(None)",
        "                if not already_streamed:",
        "                    stts.on_delta(text)",
        "                    stts.on_delta(None)",
        *_guard("streaming_tts", indent="        "),
        "        try:",
        "            _lark_pub = getattr(locals().get('self'), '_publish_execution', None)",
        "            if callable(_lark_pub):",
        "                _lark_pub('message.interim', {'text': text, 'already_streamed': bool(already_streamed)})",
        "        except Exception:",
        "            pass",
        "        return",
        *_guard("thinking"),
    ]


def reasoning() -> list[str]:
    return [
        "_lark_prev_reasoning_cb = getattr(agent, 'reasoning_callback', None)",
        "def _reasoning_cb(text):",
        "    try:",
        "        try:",
        "            _lark_message_id = ctx.event_message_id",
        "            _lark_run_current = ctx._run_still_current",
        "            _lark_session_key = getattr(ctx, 'session_key', None)",
        "        except NameError:",
        "            _lark_message_id = event_message_id",
        "            _lark_run_current = _run_still_current",
        "            _lark_session_key = None",
        "        if text and _lark_run_current():",
        f"            from {BRIDGE} import on_reasoning_delta",
        "            on_reasoning_delta(message_id=_lark_message_id, text=text, session_key=_lark_session_key)",
        *_guard("reasoning", indent="    "),
        "    if callable(_lark_prev_reasoning_cb):",
        "        _lark_prev_reasoning_cb(text)",
        "agent.reasoning_callback = _reasoning_cb",
    ]


def background_review() -> list[str]:
    return [
        "try:",
        f"    from {BRIDGE} import on_background_review_message",
        "    _lark_bg_review_sender = agent.background_review_callback",
        "    def _lark_bg_review_callback(message):",
        "        try:",
        "            _lark_message_id = ctx.event_message_id",
        "        except NameError:",
        "            _lark_message_id = event_message_id",
        "        _lark_bg_review_deferred = on_background_review_message(",
        "            message_id=_lark_message_id,",
        "            text=message,",
        "            sender=_lark_bg_review_sender,",
        "        )",
        "        if not _lark_bg_review_deferred:",
        "            _lark_bg_review_sender(message)",
        "    agent.background_review_callback = _lark_bg_review_callback",
        *_guard("background_review"),
    ]


def abort() -> list[str]:
    return [
        "try:",
        f"    from {BRIDGE} import on_message_aborted",
        "    if not locals().get('_lark_completion_done'):",
        "        _lark_result = locals().get('agent_result')",
        "        _lark_mid = (_lark_result.get('_hermes_lark_completion_id')",
        "                     if isinstance(_lark_result, dict) else None)",
        "        on_message_aborted(",
        "            message_id=_lark_mid or event.message_id,",
        "            session_key=locals().get('session_key') or locals().get('_quick_key'),",
        "        )",
        *_guard("abort"),
    ]


def stop() -> list[str]:
    return [
        "try:",
        "    if source.platform.value.lower() in ('feishu', 'lark'):",
        f"        from {BRIDGE} import on_session_aborted",
        "        await on_session_aborted(",
        "            session_key=locals().get('quick_key') or locals().get('_quick_key') or '',",
        "        )",
        *_guard("stop"),
    ]


def interrupt() -> list[str]:
    return [
        "try:",
        "    if source.platform.value.lower() in ('feishu', 'lark'):",
        f"        from {BRIDGE} import (",
        "            on_message_aborted, on_message_interrupted, on_message_started,",
        "        )",
        "        _lark_next_message_id = getattr(pending_event, 'message_id', None) or next_message_id",
        "        _lark_next_anchor_id = next_message_id",
        "        _lark_source = locals().get('next_source') or source",
        "        _lark_chat_id = getattr(_lark_source, 'chat_id', source.chat_id)",
        "        _lark_thread = getattr(_lark_source, 'thread_id', None)",
        "        _lark_route = {'thread_id': _lark_thread, 'reply_in_thread': True} if _lark_thread else {}",
        '        if result.get("interrupted") and _lark_next_message_id:',
        "            on_message_interrupted(",
        "                message_id=turn_ctx.event_message_id,",
        "                new_message_id=_lark_next_message_id,",
        "                chat_id=_lark_chat_id,",
        "                anchor_id=_lark_next_anchor_id,",
        "                session_key=locals().get('next_session_key') or locals().get('session_key'),",
        "                **_lark_route,",
        "            )",
        '        elif result.get("interrupted"):',
        "            on_message_aborted(",
        "                message_id=turn_ctx.event_message_id,",
        "                session_key=getattr(turn_ctx, 'session_key', None) or locals().get('session_key'),",
        "            )",
        "        elif pending_event is not None and _lark_next_message_id:",
        "            on_message_aborted(",
        "                message_id=turn_ctx.event_message_id,",
        "                session_key=getattr(turn_ctx, 'session_key', None) or locals().get('session_key'),",
        "            )",
        "            on_message_started(",
        "                message_id=_lark_next_message_id,",
        "                chat_id=_lark_chat_id,",
        "                anchor_id=_lark_next_anchor_id,",
        "                session_key=locals().get('next_session_key') or locals().get('session_key'),",
        "                text=(getattr(pending_event, 'text', '') or '')[:200],",
        "                **_lark_route,",
        "            )",
        *_guard("interrupt"),
    ]


def outbound_send() -> list[str]:
    return [
        "try:",
        f"    from {BRIDGE} import on_outbound_text",
        "    _lark_meta = locals().get('metadata')",
        "    _lark_notice_id = await on_outbound_text(",
        "        chat_id=chat_id, content=content, reply_to=reply_to,",
        "        **({'metadata': _lark_meta} if _lark_meta else {}),",
        "    )",
        "    if _lark_notice_id:",
        "        return SendResult(success=True, message_id=_lark_notice_id)",
        *_guard("outbound_send"),
    ]


def outbound_edit() -> list[str]:
    return [
        "try:",
        f"    from {BRIDGE} import on_outbound_edit",
        "    if on_outbound_edit(message_id=message_id, content=content):",
        "        return SendResult(success=True, message_id=message_id)",
        *_guard("outbound_edit"),
    ]


def outbound_delete() -> list[str]:
    return [
        "try:",
        f"    from {BRIDGE} import on_outbound_delete",
        "    if on_outbound_delete(message_id=message_id):",
        "        return True",
        *_guard("outbound_delete"),
    ]


def bg_deliver() -> list[str]:
    return [
        "try:",
        "    if source.platform.value.lower() in ('feishu', 'lark') and response:",
        f"        from {BRIDGE} import on_background_deliver",
        "        if 'preview' in locals():",
        "            _bg_preview = preview",
        "        else:",
        "            _bg_preview = prompt[:60] + ('...' if len(prompt) > 60 else '')",
        "        _lark_thread = getattr(source, 'thread_id', None)",
        "        _lark_meta = locals().get('_thread_metadata')",
        "        if await on_background_deliver(",
        "            chat_id=source.chat_id,",
        "            preview=_bg_preview,",
        "            content=text_content,",
        "            reply_to_message_id=event_message_id,",
        "            **({'thread_id': _lark_thread} if _lark_thread else {}),",
        "            **({'metadata': _lark_meta} if _lark_meta else {}),",
        "        ):",
        "            text_content = ''",
        "            if not images and not media_files:",
        "                return",
        *_guard("background_deliver"),
    ]


def approval() -> list[str]:
    return [
        "try:",
        f"    from {BRIDGE} import on_approval_enter",
        "    on_approval_enter(message_id=self._ctx.event_message_id)",
        *_guard("approval"),
    ]


def clarify() -> list[str]:
    return [
        "try:",
        "    import functools",
        f"    from {BRIDGE} import on_clarify_enter, on_clarify_exit",
        "    _lark_clarify_orig = agent.clarify_callback",
        "    @functools.wraps(_lark_clarify_orig)",
        "    def _lark_clarify_wrapper(*args, **kwargs):",
        "        try:",
        "            _lark_clarify_msg_id = ctx.event_message_id",
        "            _lark_clarify_chat_id = ctx._status_chat_id",
        "            _lark_clarify_sk = ctx.session_key",
        "        except Exception:",  # a renamed Hermes attribute must never break clarify itself
        "            try:",
        "                _lark_clarify_msg_id = event_message_id",
        "            except Exception:",
        "                _lark_clarify_msg_id = None",
        "            _lark_clarify_chat_id = None",
        "            _lark_clarify_sk = None",
        "        on_clarify_enter(",
        "            message_id=_lark_clarify_msg_id,",
        "            chat_id=_lark_clarify_chat_id,",
        "            session_key=_lark_clarify_sk,",
        "        )",
        "        try:",
        "            return _lark_clarify_orig(*args, **kwargs)",
        "        finally:",
        "            on_clarify_exit(",
        "                message_id=_lark_clarify_msg_id,",
        "                chat_id=_lark_clarify_chat_id,",
        "                session_key=_lark_clarify_sk,",
        "            )",
        "    agent.clarify_callback = _lark_clarify_wrapper",
        *_guard("clarify"),
    ]


def cron_deliver() -> list[str]:
    return [
        "try:",
        "    if (t.platform_name.lower() in ('feishu', 'lark')",
        "            and not getattr(t.transport, 'is_relay', False)",
        "            and not t.in_channel_surface and not t.thread_id):",
        f"        from {BRIDGE} import on_cron_deliver",
        "        _hermes_lark_cron_receipt = on_cron_deliver(",
        "            chat_id=t.chat_id, content=cleaned_delivery_content.strip(),",
        "            loop=loop, task_name=job.get('name', ''),",
        # next_run_at already points to the following occurrence.
        "            run_time=str(job.get('_scheduled_instant') or job.get('started_at')",
        "                         or job.get('last_run_at') or job.get('timestamp') or ''),",
        "            job_id=job.get('id', ''), execution_id=str(job.get('execution_id') or ''),",
        "            for_failure=bool(locals().get('for_failure')),",
        "            last_run_at=job.get('last_run_at'), started_at=job.get('started_at'),",
        "            media_files=locals().get('media_files') or [],",
        "            **({'force_document': True} if locals().get('force_document')",
        "               or getattr(t, 'force_document', False) else {}),",
        "        )",
        "        if _hermes_lark_cron_receipt:",
        "            if (isinstance(_hermes_lark_cron_receipt, dict)",
        "                    and _hermes_lark_cron_receipt.get('delivery_outcome') == 'unknown'):",
        "                unverified_targets.append(t.where)",
        "                continue",
        "            _maybe_mirror_cron_delivery(",
        "                job, t.platform_name, t.chat_id, t.mirror_text, thread_id=t.thread_id,",
        "                user_id=t.origin_user_id, enabled=t.mirror_this_target)",
        "            if not (isinstance(_hermes_lark_cron_receipt, dict)",
        "                    and _hermes_lark_cron_receipt.get('message_id')):",
        "                unverified_targets.append(t.where)",
        "            else:",
        "                try:",
        "                    reached += 1",
        "                except NameError:",
        "                    pass",
        "            continue",
        *_guard("cron_deliver"),
    ]
