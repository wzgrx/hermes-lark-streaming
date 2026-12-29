import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from hermes_lark_streaming.card.model import BlockKind
from hermes_lark_streaming.session.state import Session
from hermes_lark_streaming.transport.client import CardKitClient, ClientConfig
from hermes_lark_streaming.transport.media import deliver_media_files
from hermes_lark_streaming.transport.reply_route import (
    ReplyRoute,
    is_feishu_message_id,
    is_feishu_thread_id,
    normalize_reply_route,
)


def test_topic_and_message_anchors() -> None:
    route = normalize_reply_route("chat", reply_to="omt_topic")
    assert route == ReplyRoute("chat", "omt_topic", None, True)
    assert not route.allows_standalone_fallback
    assert route.with_anchor("om_parent") == ReplyRoute("chat", "omt_topic", "om_parent", True)
    assert route.with_anchor("omt_topic").message_id is None
    assert is_feishu_thread_id("omt_topic") and not is_feishu_thread_id(None)
    assert is_feishu_message_id("om_parent") and not is_feishu_message_id("msg-1")
    custom = normalize_reply_route("chat", reply_to="msg-1")
    assert custom.message_id == "msg-1" and custom.allows_standalone_fallback


async def test_session_topic_and_anchor() -> None:
    session = Session("omt_topic", "chat", asyncio.get_running_loop())
    assert session.reply_target is None
    session.anchor_id = "m1"
    assert session.reply_route == ReplyRoute("chat", "omt_topic", "m1", True)
    session.synthetic = True
    assert session.reply_target is None


async def test_reply_body_and_topic_guard() -> None:
    sdk = MagicMock()
    reply = sdk.im.v1.message.areply = AsyncMock(return_value=MagicMock())
    client = CardKitClient(ClientConfig("app", "secret"), sdk=sdk)
    await client.reply_card("om_parent", "card", reply_in_thread=True)
    assert reply.await_args.args[0].request_body.reply_in_thread is True
    await client.send_card("chat", {}, reply_to="m1")
    assert reply.await_args.args[0].request_body.reply_in_thread is None
    with pytest.raises(ValueError, match="omt_ thread_id"):
        await client.reply_card("omt_topic", "card")
    assert reply.await_count == 2


async def test_thread_media_as_documents() -> None:
    client = AsyncMock()
    with pytest.raises(ValueError, match="omt_ thread_id"):
        await deliver_media_files(client, "chat", ["a.png"], reply_to="omt_topic")
    assert not client.mock_calls
    sent = await deliver_media_files(
        client, "chat", ["a.png", "b.opus"], reply_to="om_parent", reply_in_thread=True, force_document=True
    )
    assert sent == client.send_file.await_count == 2
    client.upload_local_image.assert_not_awaited()
    for call in client.send_file.await_args_list:
        assert call.kwargs["reply_to"] == "om_parent" and call.kwargs["reply_in_thread"] is True


async def test_reconcile_only_trailing_answer() -> None:
    session = Session("m1", "chat", asyncio.get_running_loop())
    assert not session.reconcile_final_answer("")
    assert session.reconcile_final_answer("first")
    session.add_thought("plan")
    session.add_tool(1)
    assert session.reconcile_final_answer("prefix")
    for text in ("prefix + full", "corrected", "corrected"):
        assert session.reconcile_final_answer(text)
        assert session.answers == ["first", text]
        assert [(entry.kind, entry.text) for entry in session.timeline] == [
            (BlockKind.ANSWER, "first"),
            (BlockKind.THOUGHT, "plan"),
            (BlockKind.TOOLS, ""),
            (BlockKind.ANSWER, text),
        ]
