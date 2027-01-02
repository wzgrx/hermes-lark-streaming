import asyncio
from unittest.mock import patch

import pytest

from hermes_lark_streaming.card.model import Phase
from hermes_lark_streaming.session.state import Session
from hermes_lark_streaming.transport import DeliveryStatus, FeishuAPIError

from .test_flow import start


async def test_final_answer_replaces_its_segment_before_notices():
    session = Session("m", "c", asyncio.get_running_loop())
    session.add_answer("前文")
    session.add_tool(1)
    session.add_answer("草稿")
    answer = session.timeline[-1]
    notice = session.add_notice("处理中")
    for _ in range(2):
        assert session.reconcile_final_answer("定稿")
    assert session.answers == ["前文", "定稿"]
    assert session.timeline[-2:] == [answer, notice]
    assert (answer.text, notice.text) == ("定稿", "处理中")


@pytest.mark.parametrize("reason", ["elements", "prompt"])
async def test_handoff_rollback_keeps_interleaved_entries(make_controller, client, reason):
    ctl = make_controller()
    session = await start(ctl)
    original = session.channel
    session.add_answer("前文")
    entered, resume = asyncio.Event(), asyncio.Event()

    async def reject(*args, **kwargs):
        entered.set()
        await resume.wait()
        raise FeishuAPIError("rejected", 99991)

    with patch.object(client, "reply_card", reject):
        task = asyncio.create_task(ctl.pipeline.handoff(session, reason=reason))
        await asyncio.wait_for(entered.wait(), 3)
        session.add_answer("新")
        session.add_answer("正文")
        note = session.add_note("接上一张卡片")
        notice = session.add_notice("通知")
        resume.set()
        assert not await task
    assert session.channel is original and session.delivery_status is DeliveryStatus.DELIVERED
    assert session.blocks_offset == session.answers_offset == 0
    assert session.timeline[-2:] == [note, notice]
    session.add_thought("继续")
    blocks = session.blocks(finished=True)
    assert [b.text for b in blocks] == ["前文", "新正文", "接上一张卡片", "通知", "继续"]
    assert len({b.key for b in blocks}) == len(blocks)
    assert session.answers == ["前文", "新正文"]
    assert await ctl.pipeline.finalize(session, Phase.DONE)


async def test_rejected_seal_reflushes_unconfirmed_blocks_on_new_card(make_controller, client):
    ctl = make_controller()
    session = await start(ctl)
    session.add_answer("已提交")
    session.add_note("分隔")
    session.add_answer("草稿")
    await session.flusher.flush_now(lambda: ctl.pipeline.flush(session))
    session.add_answer("增量")
    session.add_thought("思考")
    _, tool_id = session.tracker.finish("terminal", is_error=True)
    session.add_tool(tool_id)
    session.add_answer("未提交正文")

    async def reject(channel, card):
        session.add_answer("并发追加")
        raise FeishuAPIError("rejected", 99991)

    with patch("hermes_lark_streaming.card.render.ELEMENT_BUDGET", 1), patch.object(client, "update_card", reject):
        await session.flusher.flush_now(lambda: ctl.pipeline.flush(session))
        await asyncio.sleep(0)  # run the requested reflush
    assert client.cards == 2 and session.channel.card_id == "card_2"
    view = session.view(Phase.RUNNING)
    assert view.answers == ("草稿增量", "未提交正文", "并发追加") and view.thoughts == "思考"
    assert view.steps_before == view.steps_before_failed == 0 and view.failed_steps == 1
    assert [b.text for b in view.blocks] == ["接上一张卡片", "草稿增量", "思考", "", "未提交正文", "并发追加"]
    writes = str([actions for card, _, actions in client.of("batch_update") if card == "card_2"])
    assert "已提交" not in writes and "接上一张卡片" not in writes
    assert all(text in writes for text in (*view.answers, view.thoughts))
    assert await ctl.pipeline.finalize(session, Phase.DONE)


@pytest.mark.parametrize("retry", [None, TimeoutError(), FeishuAPIError("rejected", 99991)])
async def test_unknown_seal_retries_old_card_once(make_controller, client, retry):
    ctl = make_controller()
    session = await start(ctl)
    old = session.channel
    with patch.object(client, "update_card", side_effect=[TimeoutError(), retry]) as update:
        assert await ctl.pipeline.handoff(session, reason="elements")
    assert [call.args[0] for call in update.await_args_list] == [old, old]
    assert session.delivery_status is DeliveryStatus.DELIVERED
    assert session.prior_seal_uncertain is (retry is not None)
    assert await ctl.pipeline.finalize(session, Phase.DONE)
    assert len(client.of("send_text")) == int(retry is not None)


async def test_unknown_seal_allows_fallback_after_rejected_final(make_controller, client):
    ctl = make_controller()
    session = await start(ctl)
    with patch.object(client, "update_card", side_effect=[TimeoutError(), TimeoutError()]):
        assert await ctl.pipeline.handoff(session, reason="elements")
    session.add_answer("待补发")
    client.fail["update_card"] = FeishuAPIError("rejected", 99991)
    assert not await ctl.pipeline.finalize(session, Phase.DONE)
    assert session.prior_seal_uncertain and session.delivery_status is not DeliveryStatus.UNKNOWN
    assert not client.of("send_text")


@pytest.mark.parametrize("operation", ["close_streaming", "update_card"])
async def test_cancelled_seal_adopts_and_reflushes(make_controller, client, operation):
    ctl = make_controller()
    session = await start(ctl)
    await session.flusher.flush_now(lambda: ctl.pipeline.flush(session))
    session.add_answer("未确认")
    entered = asyncio.Event()

    async def wait(*args):
        entered.set()
        await asyncio.Event().wait()

    with patch.object(client, operation, wait), patch.object(session.flusher, "request_reflush") as reflush:
        task = asyncio.create_task(ctl.pipeline.handoff(session, reason="elements"))
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        reflush.assert_called_once()
    assert session.channel.card_id == "card_2"
    assert session.prior_seal_uncertain is (operation == "update_card")
    assert session.view(Phase.RUNNING).answers == (("未确认",) if operation == "close_streaming" else ())
    assert await ctl.pipeline.finalize(session, Phase.DONE)


async def test_rejected_seal_skips_confirmed_block_after_changed_answer(make_controller, client):
    ctl = make_controller()
    session = await start(ctl)
    session.add_answer("原文A")
    session.add_note("分隔")
    session.add_answer("已确认B")
    await session.flusher.flush_now(lambda: ctl.pipeline.flush(session))
    session.answers[0] = "更新A"
    with patch.object(client, "update_card", side_effect=FeishuAPIError("rejected", 99991)):
        assert await ctl.pipeline.handoff(session, reason="elements")
    view = session.view(Phase.RUNNING)
    assert view.answers == ("更新A",)
    assert [b.text for b in view.blocks] == ["接上一张卡片", "更新A"]
    assert await ctl.pipeline.finalize(session, Phase.DONE)
    final = str(client.of("update_card")[-1])
    assert "更新A" in final and "已确认B" not in final


async def test_cancelled_handoff_reopens_original_segment(make_controller, client):
    ctl = make_controller()
    session = await start(ctl)
    session.add_answer("前")
    with patch.object(client, "create_card", side_effect=asyncio.CancelledError), pytest.raises(asyncio.CancelledError):
        await ctl.pipeline.handoff(session, reason="time_limit")
    session.add_answer("后")
    assert session.answers == ["前后"] and len(session.timeline) == 1
    assert await ctl.pipeline.finalize(session, Phase.DONE)


async def test_media_cleaned_on_seal_finalize_and_refresh(make_controller, client):
    ctl = make_controller()
    session = await start(ctl)
    directive = "\nMEDIA:/tmp/private.pdf"
    ctl.on_answer(message_id="om_1", text="首段" + directive)
    assert await ctl.pipeline.handoff_for_prompt(session)
    assert directive in session.raw_text()
    assert session.answers[0] == session.timeline[0].text
    assert session.answers[0].strip() == "首段"
    session.add_answer("插图 ![图](https://example.org/a.png)" + directive)
    session.add_notice("提示")
    with patch.object(client, "upload_image", return_value="img_resolved"):
        assert await ctl.pipeline.finalize(session, Phase.DONE)
    assert session.answers[-1] == session.timeline[-2].text
    assert session.answers[-1].strip() == "插图 ![图](img_resolved)"
    session.add_answer("补充" + directive)
    await ctl.pipeline.refresh_finished(session)
    sealed, final, refreshed = [str(card) for _, _, card in client.of("update_card")]
    assert "首段" in sealed and "img_resolved" in final and "补充" in refreshed
    assert all("MEDIA:" not in card and "private.pdf" not in card for card in (sealed, final, refreshed))


async def test_unknown_attach_stays_uncertain_after_final_update(make_controller, client):
    ctl = make_controller()
    client.fail["reply_card"] = TimeoutError()
    session = await start(ctl)
    assert not await ctl.pipeline.finalize(session, Phase.DONE)
    assert session.delivery_status is DeliveryStatus.UNKNOWN
    assert len(client.of("update_card")) == len(client.of("send_text")) == 1


@pytest.mark.parametrize("confirmed", [False, True])
async def test_unknown_update_until_confirmed_retry(make_controller, client, monkeypatch, confirmed):
    ctl = make_controller()
    session = await start(ctl)
    monkeypatch.setattr("hermes_lark_streaming.session.pipeline._FINALIZE_ATTEMPTS", 2)
    retry = None if confirmed else FeishuAPIError("rejected", 99991)
    with patch.object(client, "update_card", side_effect=[TimeoutError(), retry]):
        assert await ctl.pipeline.finalize(session, Phase.DONE) is confirmed
    assert session.delivery_status is (DeliveryStatus.DELIVERED if confirmed else DeliveryStatus.UNKNOWN)


async def test_cron_without_execution_id_scopes_results(make_controller, client):
    cron = make_controller().static.cron
    await cron("c", "失败", execution_id=":failure", job_id="a", run_time="123")
    await cron("c", "失败", for_failure=True, job_id="a", run_at=123)
    await cron("c", "失败", execution_id=":failure", job_id="b", run_time="123")
    await cron("c", "失败", for_failure=True, job_id="a", run_at=124)
    await cron("c", "成功", job_id="a", run_at=123)
    sends = client.of("send_card")
    assert len({kw["request_uuid"] for _, _, kw in sends}) == len(sends) == 4


async def test_cron_without_reliable_run_identity_sends_each_time(make_controller, client):
    cron = make_controller().static.cron
    for text in ("结果一", "结果二"):
        await cron("c", text, task_name="日报", run_time="123")
    for _ in range(2):
        await cron("c", "失败", job_id="a", execution_id=":failure")
    assert [kw for _, _, kw in client.of("send_card")] == [{}, {}, {}, {}]


def test_restore_pending_after_note_does_not_reopen_old_answer_for_reconcile() -> None:
    session = Session(message_id="m", chat_id="c", loop=None)
    session.add_answer("旧回答 A")
    marker = session.add_note("用户追问")
    session.blocks_offset = session.answers_offset = 1
    session.restore_pending(0, 1, {session.timeline[0].key}, marker)
    session.reconcile_final_answer("新回答 B")
    assert session.answers == ["旧回答 A", "新回答 B"]
