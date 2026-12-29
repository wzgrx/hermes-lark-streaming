"""Keep Feishu topic IDs separate from message anchors."""

from dataclasses import dataclass


def is_feishu_message_id(v: object) -> bool:
    return isinstance(v, str) and v.startswith("om_")


def is_feishu_thread_id(v: object) -> bool:
    return isinstance(v, str) and v.startswith("omt_")


is_message_id = is_feishu_message_id
is_thread_id = is_feishu_thread_id


@dataclass(frozen=True, slots=True)
class ReplyRoute:
    chat_id: str
    thread_id: str | None = None
    message_id: str | None = None
    reply_in_thread: bool = False

    @property
    def allows_standalone_fallback(self) -> bool:
        return not self.thread_id

    def with_anchor(self, message_id: str | None) -> "ReplyRoute":
        return normalize_reply_route(
            self.chat_id, reply_to=message_id, thread_id=self.thread_id, reply_in_thread=self.reply_in_thread
        )


def normalize_reply_route(
    chat_id: str,
    *,
    reply_to: str | None = None,
    thread_id: str | None = None,
    reply_in_thread: bool = False,
) -> ReplyRoute:
    """Accept custom message anchors, reserving the omt_ prefix exclusively for topics."""
    topic = reply_to if is_thread_id(reply_to) else None
    message_id = None if topic else reply_to
    if is_message_id(thread_id):
        message_id = message_id or thread_id
    else:
        topic = thread_id or topic
    return ReplyRoute(chat_id, topic, message_id or None, reply_in_thread or bool(topic))
