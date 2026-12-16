"""Tests for the Telegram poller's getUpdates offset kept across restarts: a new
poller starts after the last batch the old one handled, the offset is written
only once its batch is handled (a crash mid-batch gets the batch again rather
than losing it), and a missing, corrupt or other bot's stored offset starts
from Telegram's default.

Why it exists: Telegram re-delivers every update not yet confirmed by a later
getUpdates offset. Kept in memory only, a restart replayed the last batch (an
Approve tap or a message acted on twice). The Bot API is the httpx-level fake
from test_telegram.py; nothing reaches the network.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from tests.test_telegram import FakeTelegramAPI
from tests.test_telegram_progress import _install

TOKEN = "123:fake-token"


@pytest.fixture
def fake_api(monkeypatch) -> FakeTelegramAPI:
    return _install(monkeypatch, FakeTelegramAPI())


def _service(session_factory, offset_file):
    from services.notifications.telegram import TelegramService

    service = TelegramService(token=TOKEN, session_factory=session_factory)
    service.offset_file = offset_file
    return service


def _batch(*ids: int) -> dict:
    # Updates of a kind the poller only logs, so handling them needs no
    # linked chat or database row.
    return {"ok": True, "result": [{"update_id": i, "edited_message": {}} for i in ids]}


async def _poll_until_idle(service) -> None:
    """Run the real poll loop until it has nothing left to fetch (the fake
    then answers with no list, and the loop waits: stop it there)."""

    async def stop(_seconds: float) -> None:
        raise asyncio.CancelledError

    service._sleep = stop
    with pytest.raises(asyncio.CancelledError):
        await service._poll_loop()


def _offsets_asked(api: FakeTelegramAPI) -> list:
    return [payload.get("offset") for method, payload in api.calls if method == "getUpdates"]


@pytest.mark.asyncio
async def test_a_new_poller_starts_after_the_last_batch_handled(session_factory, fake_api, tmp_path):
    offset_file = tmp_path / "telegram_offset.json"
    fake_api.get_updates = [_batch(41, 42)]
    first = _service(session_factory, offset_file)
    await _poll_until_idle(first)
    await first._client.aclose()
    assert _offsets_asked(fake_api) == [None, 43]

    fake_api.calls.clear()
    second = _service(session_factory, offset_file)
    await _poll_until_idle(second)
    await second._client.aclose()
    assert _offsets_asked(fake_api) == [43]


@pytest.mark.asyncio
async def test_the_offset_is_written_only_after_its_batch_is_handled(
    session_factory, fake_api, tmp_path
):
    offset_file = tmp_path / "telegram_offset.json"
    offset_file.write_text(json.dumps({"bot": "123", "offset": 41}))
    fake_api.get_updates = [_batch(41, 42)]
    service = _service(session_factory, offset_file)
    stored_while_handling: list[int] = []

    async def handle(update):
        stored_while_handling.append(json.loads(offset_file.read_text())["offset"])

    service._handle_update = handle
    await _poll_until_idle(service)
    await service._client.aclose()
    assert stored_while_handling == [41, 41]
    assert json.loads(offset_file.read_text())["offset"] == 43


@pytest.mark.asyncio
async def test_a_crash_mid_batch_gets_the_whole_batch_again(session_factory, fake_api, tmp_path):
    offset_file = tmp_path / "telegram_offset.json"
    offset_file.write_text(json.dumps({"bot": "123", "offset": 41}))
    fake_api.get_updates = [_batch(41, 42)]
    service = _service(session_factory, offset_file)

    async def crash_on_the_second(update):
        if update["update_id"] == 42:
            raise asyncio.CancelledError  # the process stopped mid-batch

    service._handle_update = crash_on_the_second
    with pytest.raises(asyncio.CancelledError):
        await service._poll_loop()
    await service._client.aclose()
    assert json.loads(offset_file.read_text())["offset"] == 41

    fake_api.calls.clear()
    again = _service(session_factory, offset_file)
    await _poll_until_idle(again)
    await again._client.aclose()
    assert _offsets_asked(fake_api) == [41]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored",
    [
        None,  # no file yet
        "not json",
        "[]",
        json.dumps({"bot": "123"}),
        json.dumps({"bot": "123", "offset": "43"}),
        json.dumps({"bot": "123", "offset": True}),
        json.dumps({"bot": "123", "offset": -5}),
        json.dumps({"bot": "123", "offset": 0}),
        # Another bot's: its update ids say nothing about this one's.
        json.dumps({"bot": "999", "offset": 43}),
    ],
)
async def test_a_missing_or_unusable_offset_starts_from_telegram_s_default(
    session_factory, fake_api, tmp_path, stored
):
    offset_file = tmp_path / "telegram_offset.json"
    if stored is not None:
        offset_file.write_text(stored)
    service = _service(session_factory, offset_file)
    await _poll_until_idle(service)
    await service._client.aclose()
    assert _offsets_asked(fake_api) == [None]


@pytest.mark.asyncio
async def test_an_offset_that_cannot_be_written_never_stops_the_poller(
    session_factory, fake_api, tmp_path
):
    blocked = tmp_path / "a-file-not-a-dir"
    blocked.write_text("")
    fake_api.get_updates = [_batch(7), _batch(8)]
    service = _service(session_factory, blocked / "telegram_offset.json")
    await _poll_until_idle(service)
    await service._client.aclose()
    assert _offsets_asked(fake_api) == [None, 8, 9]


@pytest.mark.asyncio
async def test_without_a_file_the_offset_stays_in_memory(session_factory, fake_api):
    fake_api.get_updates = [_batch(5)]
    service = _service(session_factory, None)
    await _poll_until_idle(service)
    await service._client.aclose()
    assert _offsets_asked(fake_api) == [None, 6]
