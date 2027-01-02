from .test_flow import start


async def test_notify_and_finalizing_stay_native(make_controller):
    ctl = make_controller()
    session = await start(ctl)
    send = ctl.on_outbound_text
    assert send(chat_id="oc_1", content="正式回复", metadata={"notify": True}) is None
    session.finalizing = True
    assert send(chat_id="oc_1", content="迟到通知") is None
    assert send(chat_id="oc_1", content="迟到通知", reply_to="om_1") is None
    assert not session.timeline


async def test_delayed_busy_notice_follows_folded_event(make_controller):
    ctl = make_controller()
    old = await start(ctl, anchor_id="om_root")
    assert ctl.on_turn_folded(message_id="om_1", new_message_id="om_fold")
    busy = ctl.on_outbound(chat_id="oc_1", content="⏳ 已排队", reply_to="om_fold")
    new = await start(ctl, "om_2")
    assert await busy
    assert old.timeline[-1].text == "⏳ 已排队"
    assert ctl.on_outbound_text(chat_id="oc_1", content="进度", reply_to="om_root")
    old.finalizing = True
    for anchor in ("om_fold", "om_missing"):
        assert await ctl.on_outbound(chat_id="oc_1", content="迟到通知", reply_to=anchor) is None
    assert not new.timeline
    assert ctl.on_outbound_text(chat_id="oc_1", content="新进度")
    assert new.timeline[-1].text == "新进度"
