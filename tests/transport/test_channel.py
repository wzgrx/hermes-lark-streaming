from __future__ import annotations

import asyncio
import json

import pytest

from hermes_lark_streaming.transport.channel import CardChannel
from hermes_lark_streaming.transport.client import _card_dumps
from hermes_lark_streaming.transport.errors import FeishuAPIError
from hermes_lark_streaming.transport.limits import encode_card_json, inspect_card


def test_card_payload_matches_compact_byte_count_near_limit() -> None:
    card = {"tag": "markdown", "element_id": "answer", "content": "中"}
    card["content"] += "x" * (27_996 - inspect_card(card).json_bytes)
    assert len(json.dumps(card, ensure_ascii=False).encode("utf-8")) == 28_001
    payload = _card_dumps(card)
    assert payload == encode_card_json(card)
    assert len(payload.encode("utf-8")) == inspect_card(card).json_bytes == 27_996


@pytest.mark.asyncio
async def test_write_allocates_increasing_sequence_and_commits_on_success() -> None:
    channel = CardChannel("c")
    seen: list[int] = []

    async def op(seq: int) -> str:
        seen.append(seq)
        return "ok"

    assert await channel.write(op) == "ok"
    await channel.write(op)
    assert seen == [2, 3]
    assert channel.sequence == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unknown", [TimeoutError(), FeishuAPIError("gateway timeout", 2200), FeishuAPIError("unknown")]
)
async def test_rejection_reuses_sequence_but_unknown_outcome_spends_it(unknown: Exception) -> None:
    channel = CardChannel("c", sequence=5)
    seen: list[int] = []

    async def rejected(seq: int) -> None:
        seen.append(seq)
        raise FeishuAPIError("bad request", 99991)  # the server answered: nothing was committed

    async def ambiguous(seq: int) -> None:
        seen.append(seq)
        raise unknown

    async def fine(seq: int) -> None:
        seen.append(seq)

    with pytest.raises(FeishuAPIError):
        await channel.write(rejected)
    with pytest.raises(type(unknown)):
        await channel.write(ambiguous)
    await channel.write(fine)
    assert seen == [6, 6, 7]  # 6 reused after a rejection, 7 after the ambiguous attempt spent 6
    assert channel.sequence == 7


@pytest.mark.asyncio
async def test_sequence_conflict_skips_ahead_and_retries_once() -> None:
    from hermes_lark_streaming.transport.errors import SequenceConflictError

    channel = CardChannel("c", sequence=5)
    seen: list[int] = []

    async def behind_once(seq: int) -> None:
        seen.append(seq)
        if len(seen) == 1:
            raise SequenceConflictError("conflict", 300317)

    await channel.write(behind_once)
    assert seen == [6, 15] and channel.sequence == 15


@pytest.mark.asyncio
async def test_writes_are_mutually_exclusive() -> None:
    channel = CardChannel("c")
    running = 0
    peak = 0

    async def op(seq: int) -> int:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.005)
        running -= 1
        return seq

    results = await asyncio.gather(*(channel.write(op) for _ in range(6)))
    assert peak == 1
    assert results == [2, 3, 4, 5, 6, 7]


@pytest.mark.asyncio
async def test_advance_burns_a_sequence() -> None:
    channel = CardChannel("c")
    assert await channel.advance() == 2

    async def op(seq: int) -> int:
        return seq

    assert await channel.write(op) == 3
