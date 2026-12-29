import asyncio
from unittest.mock import patch

import pytest

from hermes_lark_streaming.card.model import Phase
from hermes_lark_streaming.session.state import State
from hermes_lark_streaming.transport import DeliveryStatus, FeishuAPIError

from .test_flow import start


async def test_topic_without_anchor_yields_to_native(make_controller, client):
    ctl = make_controller()
    session = await start(ctl, "omt_a")
    assert session.state is State.FAILED
    assert not await ctl.on_completed_wait(message_id="omt_a", answer="正文")
    assert ctl.consume_text_fallback("omt_a")
    assert not await ctl._deliver_media(session, "MEDIA:/tmp/a.pdf", gateway_delivers=False)
    assert not await ctl.on_background_deliver(chat_id="oc_1", preview="", content="正文", thread_id="omt_a")
    assert await ctl.on_outbound(chat_id="oc_1", content="♻️ Recovered reply", reply_to="omt_a") is None
    assert not client.calls


async def test_rejected_topic_retries_only_in_topic(make_controller, client):
    ctl = make_controller()
    with patch.object(client, "reply_card", side_effect=FeishuAPIError("bad", 230099)) as reply:
        session = await start(ctl, thread_id="omt_a")
    assert reply.await_count == 2 and all(c.kwargs["reply_in_thread"] for c in reply.await_args_list)
    assert session.state is State.FAILED and not client.of("send_card_entity")


async def test_topic_split_revive_retry_and_media(make_controller, client, tmp_path):
    ctl = make_controller()
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    with patch.object(client, "reply_card", return_value="om_card") as reply:
        session = await start(ctl, anchor_id="om_root", thread_id="omt_a", text="问题", session_key="sk")
        assert await ctl.pipeline.handoff(session, reason="prompt")
        with patch("hermes_lark_streaming.session.controller.deliver_media_files") as media:
            assert await ctl.on_completed_wait(message_id="om_1", answer=f"MEDIA:{pdf}", deliver_all_media=True)
            assert media.await_args.kwargs == {"reply_to": "om_root", "reply_in_thread": True}
        assert ctl.on_answer(message_id="om_1", text="后续")
        revived = ctl._sessions["om_1"]
        assert revived.reply_route == session.reply_route and revived.session_key == "sk"
        assert await ctl.on_completed_wait(message_id="om_1")
        assert ctl.retry_prompt(turn="om_1", chat_id="oc_1", click_id="click") == "问题"
        retry = await start(ctl, "click")
        assert retry.reply_route == session.reply_route
        assert await ctl.on_completed_wait(message_id="click")
    assert reply.await_count >= 3
    assert all(c.args[0] == "om_root" and c.kwargs["reply_in_thread"] for c in reply.await_args_list)


async def test_notices_match_only_their_topic(make_controller, client):
    ctl = make_controller()
    with patch.object(client, "reply_card", return_value="om_card"):
        topic = await start(ctl, thread_id="omt_a")
        assert ctl.on_outbound_text(chat_id="oc_1", content="主群") is None
        assert ctl.on_outbound_text(chat_id="oc_1", content="别处", thread_id="omt_b") is None
        main = await start(ctl, "om_2")
        assert await ctl.on_outbound(chat_id="oc_1", content="话题", metadata={"thread_id": "omt_a"})
        assert ctl.on_outbound_text(chat_id="oc_1", content="主群")
        assert topic.timeline[-1].text == "话题" and main.timeline[-1].text == "主群"
        for session in (topic, main):
            assert await ctl.on_completed_wait(message_id=session.message_id)


async def test_static_routes_and_document_cron(make_controller, client):
    ctl = make_controller()
    assert await ctl.on_outbound(chat_id="c", content="♻️ Recovered reply", reply_to="om_a", thread_id="omt_a")
    assert await ctl.on_background_deliver(
        chat_id="c", preview="", content="正文", reply_to_message_id="om_a", metadata={"reply_in_thread": True},
    )
    assert [kw for _, _, kw in client.of("send_card")] == [{"reply_to": "om_a", "reply_in_thread": True}] * 2
    assert not ctl.on_cron_deliver(chat_id="c", content="正文", loop=None, force_document=True, media_files=["a"])


@pytest.mark.parametrize("flags", [{}, {"partial": True, "answer_kept": True}, {"completed": False}])
async def test_corrected_final_answer_and_partial_stop(make_controller, client, flags):
    ctl = make_controller()
    session = await start(ctl)
    ctl.on_answer(message_id="om_1", text="旧前缀")
    assert await ctl.on_completed_wait(message_id="om_1", answer="<think>秘密</think>修正答案", **flags)
    assert session.final_phase is (Phase.STOPPED if flags else Phase.DONE)
    card = str(client.of("update_card")[-1][2])
    preserved = flags == {"completed": False}
    assert ("旧前缀" in card) == preserved
    assert ("修正答案" in card) != preserved and "秘密" not in card
    assert ("中断" in card) == bool(flags)


@pytest.mark.parametrize("error, replay", [(FeishuAPIError("bad", 99991), True), (TimeoutError(), False)])
async def test_only_rejected_final_update_allows_replay(make_controller, client, error, replay):
    ctl = make_controller()
    await start(ctl)
    client.fail["update_card"] = error
    with patch("hermes_lark_streaming.session.pipeline._FINALIZE_ATTEMPTS", 1):
        assert await ctl.on_completed_wait(message_id="om_1", answer="正文") is not replay
    assert ctl.consume_text_fallback("om_1") is replay
    assert not ctl.consume_text_fallback("om_1")


async def test_rejected_synthetic_final_preserves_fallback(make_controller, client):
    ctl = make_controller()
    ctl.on_message_started(message_id=None, chat_id="c", session_key="sk", text="[ASYNC DELEGATION COMPLETE — deleg_1]")
    client.fail["update_card"] = FeishuAPIError("bad", 99991)
    with patch("hermes_lark_streaming.session.pipeline._FINALIZE_ATTEMPTS", 1):
        assert not await ctl.on_completed_wait(message_id=ctl.synthetic_id_for("sk"), answer="正文")
    assert client.of("send_card_entity") and ctl.synthetic_id_for("sk") is None
    assert ctl.consume_synthetic_fallback("sk")
    assert not ctl.consume_synthetic_fallback("sk")


async def test_completion_owns_finalization_during_creation(make_controller, client):
    ctl = make_controller()
    entered, release = asyncio.Event(), asyncio.Event()
    create = client.create_card

    async def blocked(card):
        entered.set()
        await release.wait()
        return await create(card)

    with patch.object(client, "create_card", blocked):
        ctl.on_message_started(message_id="om_1", chat_id="oc_1", session_key="sk")
        session = ctl._sessions["om_1"]
        completion = asyncio.create_task(ctl.on_completed_wait(message_id="om_1", answer="正文"))
        await asyncio.wait_for(entered.wait(), 3)
        ctl.on_loop_stopped(session_key="sk", reason="external")
        release.set()
        assert await completion
    assert session.final_phase is Phase.DONE and len(client.of("update_card")) == 1


@pytest.mark.parametrize("state", [State.ABORTED, State.STREAMING])
async def test_split_skips_aborted_or_finalizing_session(make_controller, client, state):
    ctl = make_controller()
    session = await start(ctl)
    session.state, session.finalizing = state, state is State.STREAMING
    await ctl._split(session)
    assert session.channel.card_id == "card_1" and client.cards == 1


@pytest.mark.parametrize("failed", [False, True])
async def test_queued_media_on_unknown_update_or_failed_turn(make_controller, client, tmp_path, failed):
    ctl = make_controller()
    session = await start(ctl)
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    if not failed:
        client.fail["update_card"] = TimeoutError()
    with patch("hermes_lark_streaming.session.controller.deliver_media_files") as media:
        assert await ctl.on_completed_wait(message_id="om_1", answer=f"MEDIA:{pdf}", is_error=failed,
                                           deliver_all_media=True)
        if failed:
            media.assert_not_awaited()
        else:
            assert session.delivery_status is DeliveryStatus.UNKNOWN
            media.assert_awaited_once_with(client, "oc_1", [str(pdf)], reply_to="om_1")


@pytest.mark.parametrize("failed", [False, True])
async def test_approval_and_external_stop_are_idempotent(make_controller, client, failed):
    ctl = make_controller()
    session = await start(ctl, session_key="sk")
    ctl.on_approval_enter(message_id="om_1")
    with patch.object(ctl, "_wake") as wake:
        ctl.on_approval_settled(session_key="sk")
        ctl.on_approval_settled(message_id="om_1")
        wake.assert_called_once_with(session)
    assert session.state is State.STREAMING
    assert ctl.defer_background_review(message_id="om_1", text="后台评审", sender=pytest.fail)
    if failed:
        session.mark_failed()
        assert session.has_card and session.final_phase is None
    for _ in range(2):
        ctl.on_loop_stopped(session_key="sk", reason="external")
    async with asyncio.timeout(3):
        while ctl._sessions:
            await asyncio.sleep(0.01)
    assert session.final_phase is Phase.STOPPED and len(client.of("update_card")) == 1
    assert not session.reviews and "后台评审" in str(client.of("update_card"))
