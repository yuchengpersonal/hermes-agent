"""Throttled tool-progress lines land mid-turn and survive idle cancel (#172947).

Two rapid tool events: the second line is held by the 1.5 s edit throttle. It used to
stay invisible for the whole next tool (the throttle branch never marked the update
owed) and drop entirely when turn-end cancel landed in the idle ``queue.Empty`` sleep,
whose handler cannot reach the sibling ``CancelledError`` clause. Drives the real
progress loop; only the platform transport is a fake.
"""

import asyncio
import queue
from types import SimpleNamespace

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.run_turn_progress import GatewayTurnProgressMixin
from tests.waiting import async_wait_until


class RecordingAdapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="<redacted>"), Platform.TELEGRAM)
        self.sent, self.edits, self.typing = [], [], []

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        self.sent.append(content)
        return SendResult(success=True, message_id=f"m{len(self.sent)}")

    async def edit_message(self, chat_id, message_id, content) -> SendResult:
        self.edits.append(content)
        return SendResult(success=True, message_id=message_id)

    async def send_typing(self, chat_id, metadata=None) -> None:
        self.typing.append(chat_id)

    async def get_chat_info(self, chat_id: str):
        return {"id": chat_id}


def _loop(adapter):
    loop = GatewayTurnProgressMixin()
    progress_queue = queue.Queue()
    loop._ctx = SimpleNamespace(
        source=SimpleNamespace(chat_id="-1001"), _progress_metadata={}, _progress_reply_to=None,
        _cleanup_progress=False, _cleanup_msg_ids=[], _run_still_current=lambda: True,
        agent_holder=[SimpleNamespace(is_interrupted=False)], progress_queue=progress_queue,
        last_progress_msg=[None], repeat_count=[0], progress_grouping="grouped",
        _native_slack_task_cards=False, event_message_id=None)
    loop._runner = SimpleNamespace(_delivery_adapter_for=lambda source: adapter)
    return loop, progress_queue


@pytest.mark.asyncio
async def test_throttled_progress_line_lands_mid_turn_without_a_duplicate_on_cancel():
    adapter = RecordingAdapter()
    loop, progress_queue = _loop(adapter)
    progress_queue.put("alpha probe")
    progress_queue.put("omega probe")
    task = asyncio.create_task(loop.send_progress_messages())
    try:
        # No third event arrives: the held line must edit in once the throttle closes.
        await async_wait_until(lambda: adapter.edits, timeout=5, what="throttled progress edit")
        assert adapter.edits == ["alpha probe\nomega probe"]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert adapter.edits == ["alpha probe\nomega probe"]  # cancel flush skips the on-screen text


@pytest.mark.asyncio
async def test_progress_line_queued_at_idle_cancel_still_lands():
    adapter = RecordingAdapter()
    loop, progress_queue = _loop(adapter)
    progress_queue.put("alpha probe")
    task = asyncio.create_task(loop.send_progress_messages())
    await async_wait_until(lambda: adapter.typing, timeout=5, what="progress bubble sent")
    progress_queue.put("omega probe")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert adapter.edits == ["alpha probe\nomega probe"]
