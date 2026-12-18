"""Tests for a turn's progress as one chat message edited in place (channels that
can edit: Telegram, Slack): the first line after the grace period, later steps
as edits at most every EDIT_INTERVAL_S with only the newest state sent, at most
MAX_LINES lines of at most MAX_LINE_CHARS, a phrase repeated back-to-back shown
once with a count, and the message deleted when the reply goes (edited to
"Done." when it cannot be). A failed send, edit or delete is logged and never
breaks or holds up the turn.

Why it exists: separate lines filled the chat with status noise; one message
that keeps up with the turn and then goes away does not. Time is the fake clock
of test_telegram_progress.py; send, edit and delete are fakes, so nothing
reaches the network.
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

import pytest

from services.notifications import progress
from services.notifications.progress import TurnProgress
from tests.test_telegram_progress import FakeClock, close, settle, tool_call


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(progress, "_now", fake.now)
    monkeypatch.setattr(progress, "_sleep", fake.sleep)
    return fake


class Chat:
    """A chat that can edit and delete: records every call with the fake
    time, and fails whichever kind of call it is told to."""

    def __init__(self, clock: FakeClock, *, fail: tuple[str, ...] = ()) -> None:
        self.clock = clock
        self.fail = set(fail)
        self.calls: list[tuple[float, str, Any, Optional[str]]] = []
        self._next_id = 100

    async def send(self, text: str) -> Optional[int]:
        self.calls.append((self.clock.t, "send", None, text))
        if "send" in self.fail:
            raise RuntimeError("chat down")
        self._next_id += 1
        return self._next_id

    async def edit(self, handle: int, text: str) -> bool:
        self.calls.append((self.clock.t, "edit", handle, text))
        if "edit" in self.fail:
            raise RuntimeError("chat down")
        return True

    async def delete(self, handle: int) -> bool:
        self.calls.append((self.clock.t, "delete", handle, None))
        if "delete" in self.fail:
            return False
        return True

    def turn(self) -> TurnProgress:
        return TurnProgress(self.send, edit=self.edit, delete=self.delete)

    def kinds(self) -> list[str]:
        return [kind for _, kind, _, _ in self.calls]

    def shown(self) -> Optional[str]:
        """What the progress message says now."""
        text = None
        for _, kind, _, body in self.calls:
            if kind in ("send", "edit"):
                text = body
        return text


async def finish(turn: TurnProgress, clock: FakeClock) -> None:
    """Close the turn's progress, then let its clean-up run."""
    await close(turn, clock)
    if turn.cleanup is not None:
        await asyncio.wait_for(turn.cleanup, timeout=1)


@pytest.mark.asyncio
async def test_the_first_line_waits_out_the_grace_period_and_later_steps_edit_it(clock):
    chat = Chat(clock)
    turn = chat.turn()
    await clock.advance(0.5)
    await turn.on_event(tool_call("web.search"))
    await clock.advance(1.0)
    assert chat.calls == []  # 1.5 s in: a quick answer would still arrive alone
    await clock.advance(0.5)
    assert chat.calls == [(2.0, "send", None, "Searching the web…")]

    await turn.on_event(tool_call("web.fetch_page", host="example.com"))
    await clock.advance(1.0)
    assert len(chat.calls) == 1  # 3.0 s: not EDIT_INTERVAL_S since the send
    await clock.advance(0.5)
    assert chat.calls[-1] == (3.5, "edit", 101, "Searching the web…\nReading example.com…")
    assert progress.EDIT_INTERVAL_S == 1.5
    await finish(turn, clock)


@pytest.mark.asyncio
async def test_while_an_edit_waits_only_the_newest_state_goes_out(clock):
    chat = Chat(clock)
    turn = chat.turn()
    await clock.advance(2)
    await turn.on_event(tool_call("web.search"))
    await settle()
    await turn.on_event(tool_call("web.fetch_page", host="example.com"))
    await turn.on_event(tool_call("browser.read", action="open", host="canvas.nyit.edu"))
    await clock.advance(1.5)
    assert chat.kinds() == ["send", "edit"]
    assert chat.shown() == ("Searching the web…\nReading example.com…\nOpening canvas.nyit.edu…")
    await finish(turn, clock)


@pytest.mark.asyncio
async def test_a_phrase_repeated_back_to_back_is_shown_once_with_a_count(clock):
    chat = Chat(clock)
    turn = chat.turn()
    await clock.advance(2)
    for _ in range(3):
        await turn.on_event(tool_call("web.search"))
        await clock.advance(2)
    await turn.on_event(tool_call("browser.read", action="snapshot"))
    await turn.on_event(tool_call("web.search"))
    await clock.advance(2)
    assert chat.shown() == "Searching the web… ×3\nReading the page…\nSearching the web…"
    await finish(turn, clock)


@pytest.mark.asyncio
async def test_the_message_shows_the_newest_eight_lines(clock):
    chat = Chat(clock)
    turn = chat.turn()
    names = [
        "web.search",
        "canvas.get_courses",
        "canvas.get_grades",
        "google_workspace.get_messages",
        "google_workspace.get_events",
        "reminders.list",
        "system.capabilities",
        "robinhood.get_crypto_prices",
        "watch.list",
        "web.research",
    ]
    await clock.advance(2)
    for name in names:
        await turn.on_event(tool_call(name))
        await clock.advance(2)
    lines = chat.shown().split("\n")
    assert len(lines) == progress.MAX_LINES == 8
    assert lines[0] == "Checking your grades…"
    assert lines[-1] == "Reading several sources…"
    await finish(turn, clock)


@pytest.mark.asyncio
async def test_no_line_is_longer_than_its_cap(clock, monkeypatch):
    monkeypatch.setattr(progress, "phrase_for", lambda event: "x" * 300)
    chat = Chat(clock)
    turn = chat.turn()
    await clock.advance(2)
    await turn.on_event(tool_call("web.search"))
    await settle()
    (line,) = chat.shown().split("\n")
    assert len(line) == progress.MAX_LINE_CHARS == 120 and line.endswith("…")
    await finish(turn, clock)


@pytest.mark.asyncio
async def test_the_progress_message_is_deleted_once_the_reply_may_go(clock):
    chat = Chat(clock)
    turn = chat.turn()
    await clock.advance(2)
    await turn.on_event(tool_call("web.search"))
    await settle()
    await finish(turn, clock)
    assert chat.kinds() == ["send", "delete"]
    assert chat.calls[-1][2] == 101
    # Nothing more after the turn ended.
    await turn.on_event(tool_call("desktop.screenshot"))
    await clock.advance(10)
    assert chat.kinds() == ["send", "delete"]


@pytest.mark.asyncio
async def test_a_message_that_cannot_be_deleted_is_edited_to_done(clock):
    chat = Chat(clock, fail=("delete",))
    turn = chat.turn()
    await clock.advance(2)
    await turn.on_event(tool_call("web.search"))
    await settle()
    await finish(turn, clock)
    assert chat.kinds() == ["send", "delete", "edit"]
    assert chat.calls[-1][2:] == (101, "Done.")


@pytest.mark.asyncio
async def test_a_turn_that_ends_within_the_grace_period_sends_and_deletes_nothing(clock):
    chat = Chat(clock)
    turn = chat.turn()
    await clock.advance(0.5)
    await turn.on_event(tool_call("web.search"))
    await clock.advance(1.0)
    await turn.aclose()
    await clock.advance(10)
    assert chat.calls == [] and turn.cleanup is None


@pytest.mark.asyncio
async def test_a_failed_send_is_tried_again_with_the_next_step(clock):
    chat = Chat(clock, fail=("send",))
    turn = chat.turn()
    await clock.advance(2)
    await turn.on_event(tool_call("web.search"))
    await clock.advance(2)
    chat.fail.clear()
    await turn.on_event(tool_call("desktop.screenshot"))
    await clock.advance(2)
    assert chat.kinds() == ["send", "send"]
    assert chat.shown() == "Searching the web…\nTaking a screenshot…"
    await finish(turn, clock)
    assert chat.kinds()[-1] == "delete"


@pytest.mark.asyncio
async def test_failed_edits_never_hold_up_the_turn(clock):
    chat = Chat(clock, fail=("edit", "delete"))
    turn = chat.turn()
    await clock.advance(2)
    await turn.on_event(tool_call("web.search"))
    await clock.advance(2)
    await turn.on_event(tool_call("desktop.screenshot"))
    await clock.advance(2)
    await finish(turn, clock)
    # The send, the failed edit, the failed delete and the failed "Done.".
    assert chat.kinds() == ["send", "edit", "delete", "edit"]


@pytest.mark.asyncio
async def test_a_hung_delete_never_holds_the_reply_back(clock):
    hang = asyncio.Event()
    chat = Chat(clock)

    async def delete(handle: int) -> bool:
        await hang.wait()
        return True

    turn = TurnProgress(chat.send, edit=chat.edit, delete=delete)
    await clock.advance(2)
    await turn.on_event(tool_call("web.search"))
    await settle()
    await clock.advance(progress.REPLY_GAP_S)
    # Nothing moves the clock here: closing must not wait on the delete.
    await asyncio.wait_for(turn.aclose(), timeout=1)
    assert turn.cleanup is not None and not turn.cleanup.done()
    hang.set()
    await asyncio.wait_for(turn.cleanup, timeout=1)


@pytest.mark.asyncio
async def test_the_reply_waits_until_the_last_edit_is_a_second_old(clock):
    chat = Chat(clock)
    turn = chat.turn()
    await clock.advance(2)
    await turn.on_event(tool_call("web.search"))
    await settle()
    await turn.on_event(tool_call("desktop.screenshot"))
    await clock.advance(1.5)
    assert chat.kinds() == ["send", "edit"]
    closing = asyncio.create_task(turn.aclose())
    await clock.advance(0.5)
    assert not closing.done()  # the edit at 3.5 s is not a second old yet
    await clock.advance(0.5)
    await asyncio.wait_for(closing, timeout=1)
    assert clock.t == 4.5
    await asyncio.wait_for(turn.cleanup, timeout=1)
