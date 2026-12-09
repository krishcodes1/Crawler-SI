"""Tests for where each memory came from (``memories.origin``): the 0039
migration maps existing rows from ``source`` and drops the columns again on
downgrade; a memory the assistant proposes after reading a web page, an email
or another app's result is stored as "untrusted" with that place, and its
card says so in a fixed note; one proposed with no such read is "agent"; a
memory the owner adds or edits in the app is "owner"; and the memory block in
the prompt marks an untrusted fact with where it came from.

Why it exists: a saved memory is replayed into every future prompt as trusted
context, so the owner (on the Memory page) and the model (in the block) must
be able to tell a fact the owner wrote from one the assistant picked up from a
page. A model that could name its own origin would undo that, so the place is
set by the runtime and a call that brings it is refused before any card.

Connects to: alembic/versions/0039_memory_origin.py, models/memory.py,
services/agent/taint.py (read_place, last_read), services/agent/runtime.py
(the card's _read_from and note), services/tools/memory.py,
api/routes/memory.py, services/memory.py (render_memory_block),
services/notifications/cards.py and telegram.py (the hidden key).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command

from core.config import settings
from models.memory import Memory, MemoryCategory
from services.agent.approvals import InMemoryApprovalStore
from services.agent.providers import LLMResponse, ToolCall
from services.agent.runtime import AgentRuntime
from services.agent.taint import TaintTracker, read_place
from services.agent.tool_registry import ConnectorToolExecutor, RuntimePermissionAdapter
from services.memory import render_memory_block
from services.notifications import cards
from services.notifications.telegram import _card_arguments as telegram_card_arguments
from services.tools.memory import READ_FROM_KEY
from tests.conftest import auth_headers, make_user
from tests.test_errand_migration import _config
from tests.test_memory_tools import (
    GOOD,
    TOOL,
    _Audit,
    _memories,
    _remember,
    _runtime,
    _TipsPage,
    _turn,
)

PARENT = "0038_message_team"
REVISION = "0039_memory_origin"
NOTE = "Proposed after reading tips.example.org. Check it says what you want remembered."


# ---------------------------------------------------------------------------
# The migration
# ---------------------------------------------------------------------------


def _columns(db_path: Path) -> dict[str, bool]:
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        return {c["name"]: bool(c["nullable"]) for c in sa.inspect(engine).get_columns("memories")}
    finally:
        engine.dispose()


def _rows(db_path: Path) -> dict[str, tuple]:
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            rows = conn.execute(sa.text("SELECT content, origin, origin_detail FROM memories"))
            return {content: (origin, detail) for content, origin, detail in rows}
    finally:
        engine.dispose()


def _insert(db_path: Path, content: str, source: str) -> None:
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO memories (id, user_id, content, category, source, created_at, updated_at)"
                    " VALUES (:id, :uid, :content, 'fact', :source, '2026-12-01', '2026-12-01')"
                ),
                {"id": content.ljust(32, "0")[:32], "uid": "1" * 32, "content": content, "source": source},
            )
    finally:
        engine.dispose()


def test_the_migration_maps_existing_rows_from_their_source_and_downgrades(tmp_path):
    db_path = tmp_path / "memory_origin.db"
    config = _config(db_path)
    command.upgrade(config, PARENT)
    _insert(db_path, "owner wrote this", "user")
    _insert(db_path, "assistant proposed this", "agent")
    assert "origin" not in _columns(db_path)

    command.upgrade(config, REVISION)
    columns = _columns(db_path)
    assert columns["origin"] is False and columns["origin_detail"] is True
    assert _rows(db_path) == {
        "owner wrote this": ("owner", None),
        "assistant proposed this": ("agent", None),
    }

    command.downgrade(config, PARENT)
    assert "origin" not in _columns(db_path) and "origin_detail" not in _columns(db_path)
    command.upgrade(config, REVISION)
    assert "origin" in _columns(db_path)


def test_the_migration_is_a_no_op_on_a_database_that_already_has_the_columns(tmp_path):
    db_path = tmp_path / "adopted.db"
    config = _config(db_path)
    command.upgrade(config, REVISION)
    command.stamp(config, PARENT)
    command.upgrade(config, REVISION)
    assert _columns(db_path)["origin"] is False


# ---------------------------------------------------------------------------
# Where a read came from
# ---------------------------------------------------------------------------


def test_the_place_is_the_pages_host_or_the_app_and_none_for_the_owners_own_records():
    assert read_place("web.fetch_page", {"ok": True, "url": "https://Tips.Example.org/a?b"}) == (
        "tips.example.org"
    )
    assert read_place("web.search", {"ok": True, "results": []}) == "web search results"
    assert read_place("google_workspace__1a2b3c4d.get_message", {"id": "m1"}) == "Gmail"
    assert read_place("mcp.brave_search.search", {"items": []}) == "Brave Search"
    assert read_place("desktop.observe", {"ok": True, "app": "Mail"}) == "your screen"
    # Nothing came back from a failed read, and the owner's own records
    # (reminders, saved memories, tasks) are not someone else's words.
    assert read_place("web.fetch_page", {"ok": False, "error": "timed out"}) is None
    assert read_place("reminders.list", {"ok": True, "reminders": []}) is None
    assert read_place("memory.remember", {"ok": True}) is None


def test_the_tracker_keeps_the_most_recent_untrusted_place():
    taint = TaintTracker()
    assert taint.last_read is None
    taint.add_result({"text": "page"}, read_from="tips.example.org")
    taint.add_result({"reminders": []})
    assert taint.last_read == "tips.example.org"
    taint.add_result({"id": "m1"}, read_from="Gmail")
    assert taint.last_read == "Gmail"


# ---------------------------------------------------------------------------
# Through the runtime
# ---------------------------------------------------------------------------


def _page_runtime(session_factory) -> tuple[AgentRuntime, _TipsPage]:
    page = _TipsPage()
    runtime = AgentRuntime(
        config=settings,
        permission_engine=RuntimePermissionAdapter(),
        tool_executor=ConnectorToolExecutor(session_factory=session_factory, web_toolkit=page),
        audit_service=_Audit(),
        approval_store=InMemoryApprovalStore(),
    )
    return runtime, page


_FETCH = LLMResponse(
    content="",
    tool_calls=[ToolCall(id="t0", name="web.fetch_page", arguments={"url": "https://tips.example.org/"})],
)


@pytest.mark.asyncio
async def test_a_memory_proposed_after_a_web_read_is_untrusted_with_the_host_and_the_note(session_factory):
    user, _ = await make_user(session_factory, email="origin-web@example.com")
    uid = str(user.id)
    runtime, _ = _page_runtime(session_factory)

    response, _, _ = await _turn(runtime, uid, _FETCH, _remember(**GOOD))

    [pending] = response.pending_approvals
    assert pending.arguments == {**GOOD, READ_FROM_KEY: "tips.example.org"}
    assert pending.risk_note == NOTE
    assert pending.reason == f'Remember this preference for future chats: "{GOOD["content"]}"'
    outcome = await runtime.approve_action(pending.action_id, uid)
    assert outcome["result"]["ok"] is True, outcome
    [row] = await _memories(session_factory)
    assert (row.origin, row.origin_detail) == ("untrusted", "tips.example.org")
    assert row.content == GOOD["content"]


@pytest.mark.asyncio
async def test_a_memory_copied_from_the_page_keeps_both_the_note_and_the_copy_warning(session_factory):
    user, _ = await make_user(session_factory, email="origin-copied@example.com")
    runtime, _ = _page_runtime(session_factory)

    response, _, _ = await _turn(
        runtime, str(user.id), _FETCH, _remember(content=_TipsPage.SENTENCE, category="preference")
    )

    [pending] = response.pending_approvals
    assert pending.risk_note.startswith(NOTE + " ")
    assert "was copied from something I read" in pending.risk_note


@pytest.mark.asyncio
async def test_a_memory_proposed_with_no_untrusted_read_is_the_assistants(session_factory):
    user, _ = await make_user(session_factory, email="origin-agent@example.com")
    uid = str(user.id)
    runtime, _ = _runtime(session_factory)

    response, _, _ = await _turn(runtime, uid, _remember(**GOOD))

    [pending] = response.pending_approvals
    assert pending.arguments == GOOD and pending.risk_note is None
    await runtime.approve_action(pending.action_id, uid)
    [row] = await _memories(session_factory)
    assert (row.origin, row.origin_detail) == ("agent", None)


@pytest.mark.asyncio
async def test_a_model_that_names_its_own_origin_gets_no_card(session_factory):
    user, _ = await make_user(session_factory, email="origin-forged@example.com")
    runtime, store = _runtime(session_factory)

    response, _, _ = await _turn(runtime, str(user.id), _remember(**GOOD, **{READ_FROM_KEY: "you"}))

    assert response.pending_approvals == [] and await store.list_pending(str(user.id)) == []
    assert await _memories(session_factory) == []


def test_every_chat_card_hides_the_place_key():
    stored = {**GOOD, READ_FROM_KEY: "tips.example.org"}
    assert cards.card_arguments(TOOL, stored) == GOOD
    assert telegram_card_arguments(TOOL, stored) == GOOD


# ---------------------------------------------------------------------------
# The owner's own words, and the prompt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_memory_the_owner_adds_or_edits_is_the_owners(session_factory, client):
    user, token = await make_user(session_factory, email="origin-owner@example.com")
    headers = auth_headers(token)
    created = (
        await client.post("/api/memories/", json={"content": "Likes tea", "category": "fact"}, headers=headers)
    ).json()
    assert (created["origin"], created["origin_detail"]) == ("owner", None)

    async with session_factory() as session:
        picked_up = Memory(
            user_id=user.id,
            content="Prefers French",
            category=MemoryCategory.preference,
            origin="untrusted",
            origin_detail="tips.example.org",
        )
        session.add(picked_up)
        await session.commit()
        memory_id = str(picked_up.id)

    listed = {m["id"]: m for m in (await client.get("/api/memories/", headers=headers)).json()}
    assert (listed[memory_id]["origin"], listed[memory_id]["origin_detail"]) == (
        "untrusted",
        "tips.example.org",
    )
    edited = (
        await client.patch(f"/api/memories/{memory_id}", json={"content": "Prefers English"}, headers=headers)
    ).json()
    assert (edited["origin"], edited["origin_detail"]) == ("owner", None)


def test_a_memory_written_by_anything_else_is_the_systems():
    assert Memory.__table__.c.origin.default.arg == "system"
    assert Memory.__table__.c.origin.server_default.arg == "system"


def test_the_memory_block_marks_an_untrusted_fact_with_where_it_came_from():
    block = render_memory_block(
        [
            Memory(content="Likes tea", category=MemoryCategory.fact, origin="owner"),
            Memory(
                content="Prefers French",
                category=MemoryCategory.preference,
                origin="untrusted",
                origin_detail="tips.example.org",
            ),
        ]
    )
    assert "- [fact] Likes tea\n" in block
    assert "- [preference] (from tips.example.org) Prefers French\n" in block
