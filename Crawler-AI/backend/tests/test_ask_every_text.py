"""Tests for "Ask me about every text" (services/imessage/autopilot.py): the
poller takes one-on-one texts from anyone (never group chats, never the
owner's own, never a sender another trigger lists); its run reads with
documents.find and web.search and only proposes (a text back or an email),
with "Book without asking" locked off; a waiting card tells the Mac in fixed
words. Also documents.find / resolve (names only, ~/Documents only, no way
out by a link), and Gmail's send_email attachment, checked for the card and
again at send. Nothing here opens the real Messages database, the real
Documents folder or runs osascript.
"""

from __future__ import annotations

import asyncio
import base64
import email
import email.policy
import json
import os
import uuid
from datetime import timedelta
from typing import Any

import pytest

from services.connectors.base import ConnectorError, UserConfirmationRequired
from services.connectors.google_api.mime import build_raw
from services.imessage import autopilot
from services.imessage.poller import IMessagePoller
from services.tools import documents
from services.tools import imessage as reply_tool
from tests.conftest import auth_headers, make_user
from tests.test_connectors_behavior import _google, _json_ok, _Recorder, _wired
from tests.test_text_autopilot import (
    FRIEND,
    NOW,
    STRANGER,
    Kicks,
    add_message,
    add_trigger,
    events_of,
    make_chat_db,
)


async def everyone_trigger(session_factory, user) -> str:
    async with session_factory() as session:
        return await autopilot.ask_everyone(session, user.id)


# ── the poller ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_everyone_takes_one_to_one_texts_from_anyone_but_not_a_listed_sender(
    session_factory, tmp_path
):
    path = str(tmp_path / "chat.db")
    db = make_chat_db(path)
    owner, _token = await make_user(session_factory, "everyone@example.com")
    everyone = await everyone_trigger(session_factory, owner)
    poller = IMessagePoller(session_factory, triggers=Kicks(), path=path, clock=lambda: NOW)
    assert await poller.sweep() == 0  # starts at the newest text

    stranger = add_message(db, 2, 2, "can you send me your resume at pal@example.com")
    add_message(db, 3, 1, "group chat: send it to all of us")
    add_message(db, 2, 2, "ok", mine=True)
    assert await poller.sweep() == 1
    assert [f["rowid"] for f in await events_of(session_factory, everyone)] == [stranger]

    # A sender a booking trigger lists is that trigger's alone.
    listed = await add_trigger(session_factory, owner)
    await poller.sweep()  # the new trigger's baseline
    friend = add_message(db, 1, 1, "dinner at 7?")
    await poller.sweep()
    assert [f["rowid"] for f in await events_of(session_factory, listed)] == [friend]
    assert [f["rowid"] for f in await events_of(session_factory, everyone)] == [stranger]


# ── the owner's route ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_route_makes_one_everyone_trigger_and_book_without_asking_stays_off(
    client, session_factory
):
    from sqlalchemy import select

    from models.event_trigger import EventTrigger

    owner, token = await make_user(session_factory, "ask-route@example.com")
    first = await client.post("/api/triggers/imessage/everyone", headers=auth_headers(token))
    assert first.status_code == 201, first.text
    again = await client.post("/api/triggers/imessage/everyone", headers=auth_headers(token))
    assert again.json()["trigger_id"] == first.json()["trigger_id"]
    trigger_id = first.json()["trigger_id"]

    on = await client.put(
        f"/api/triggers/{trigger_id}/autopilot", json={"on": True}, headers=auth_headers(token)
    )
    assert on.status_code == 422
    async with session_factory() as session:
        rows = (
            await session.execute(select(EventTrigger).where(EventTrigger.user_id == owner.id))
        ).scalars().all()
    [row] = rows
    assert autopilot.is_everyone(row) and row.autopilot is False
    assert row.max_runs_per_day == autopilot.EVERYONE_MAX_RUNS
    assert (await client.post("/api/triggers/imessage/everyone")).status_code == 401


# ── the run ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_an_everyone_run_only_proposes_and_a_waiting_card_tells_the_mac(
    session_factory, tmp_path, monkeypatch
):
    from services.automation.runner import UnattendedOutcome
    from services.notifications.event_triggers import TriggerService

    path = str(tmp_path / "chat.db")
    db = make_chat_db(path)
    owner, _token = await make_user(session_factory, "ask-run@example.com")
    trigger_id = await everyone_trigger(session_factory, owner)
    clock = {"now": NOW}
    poller = IMessagePoller(session_factory, path=path, clock=lambda: clock["now"])
    await poller.sweep()
    add_message(db, 2, 2, "Krish can you send me ur resume in pal@example.com")
    await poller.sweep()

    seen: list[Any] = []

    class Runner:
        async def run(self, request):
            report = autopilot.TARGET.get()
            seen.append((request, report, autopilot.system_prompt()))
            # Even a free booking click or a text back never skips its card.
            assert await autopilot.uncarded(
                type("R", (), {"origin": request.origin})(), autopilot.REPLY_TOOL, {"text": "hi"}, None
            ) is None
            return UnattendedOutcome(
                status="ok", reply="They want your resume.", cards=1, run_id=request.run_id
            )

    async def on() -> bool:
        return True

    told: list[tuple[str, str]] = []

    async def tell_mac(subtitle, text):
        told.append((subtitle, text))
        return True

    outbox: list[str] = []

    async def send(_user, text):
        outbox.append(str(text))
        return True

    monkeypatch.setattr(autopilot, "_runner", Runner())
    monkeypatch.setattr(autopilot, "_enabled", on)
    monkeypatch.setattr(autopilot, "_path", path)
    monkeypatch.setattr(autopilot, "tell_mac", tell_mac)
    service = TriggerService(
        session_factory,
        executor=None,
        send=send,
        enabled=on,
        runs_enabled=on,
        runner=Runner(),
        clock=lambda: clock["now"],
        scan=lambda text: True,
    )
    clock["now"] = NOW + timedelta(seconds=autopilot.QUIET_SECONDS + 1)
    await service.act_now([uuid.UUID(trigger_id)])
    await asyncio.gather(*service._running)

    [(request, report, prompt)] = seen
    assert report.ask_first is True and report.autopilot is False and report.sender == STRANGER
    assert request.reads == autopilot.ASK_READS and request.writes == autopilot.ASK_WRITES
    assert not any(r.startswith("browser.") for r in request.reads)
    assert prompt == autopilot.ASK_SYSTEM_PROMPT
    assert autopilot.EVERYONE_PROMPT in request.prompt and STRANGER in request.prompt
    assert told == [(f"{STRANGER} texted you", "Crawler has something waiting for your OK.")]
    [summary] = outbox
    assert "Nothing goes out until you approve it." in summary
    assert "Book without asking" not in summary


@pytest.mark.asyncio
async def test_an_approved_text_back_goes_only_to_someone_who_texted_an_active_everyone_trigger(
    session_factory,
):
    owner, _token = await make_user(session_factory, "ask-reply@example.com")
    trigger_id = await everyone_trigger(session_factory, owner)
    toolkit = reply_tool.IMessageToolkit(session_factory)
    assert await toolkit._allowed(str(owner.id), trigger_id, FRIEND)
    other, _ = await make_user(session_factory, "ask-reply-other@example.com")
    assert not await toolkit._allowed(str(other.id), trigger_id, FRIEND)
    assert autopilot.listens_to({"senders": [FRIEND]}, FRIEND)
    assert not autopilot.listens_to({"senders": [FRIEND]}, STRANGER)
    assert not autopilot.listens_to({"everyone": "yes"}, STRANGER)


def test_tell_mac_passes_the_words_as_argv_only(monkeypatch):
    calls: list[tuple[Any, ...]] = []

    class Proc:
        returncode = 0

        async def wait(self):
            return 0

    async def spawn(*argv, **_kw):
        calls.append(argv)
        return Proc()

    monkeypatch.setattr(autopilot.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr("sys.platform", "darwin")
    subtitle = '" & (do shell script "rm -rf ~") & "'
    assert asyncio.run(autopilot.tell_mac(subtitle, "waiting")) is True
    [argv] = calls
    assert argv[:4] == ("/usr/bin/osascript", "-e", autopilot.NOTIFY_SCRIPT, "--")
    assert argv[4:] == (subtitle, "waiting")
    assert subtitle not in autopilot.NOTIFY_SCRIPT


# ── documents.find and resolve ───────────────────────────────────────────────


@pytest.fixture
def docs(tmp_path, monkeypatch):
    home = tmp_path / "home"
    top = home / "Documents"
    (top / "Jobs").mkdir(parents=True)
    (top / ".secret").mkdir()
    (top / "Jobs" / "Krish Resume 2026.pdf").write_bytes(b"%PDF new")
    (top / "Resume old.docx").write_bytes(b"old")
    os.utime(top / "Resume old.docx", (1_600_000_000, 1_600_000_000))
    (top / ".secret" / "resume.pdf").write_bytes(b"hidden")
    (top / ".resume-hidden.pdf").write_bytes(b"hidden")
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"not yours")
    (top / "resume link.pdf").symlink_to(outside)
    (home / "Downloads").mkdir()
    (home / "Downloads" / "swe resume.pdf").write_bytes(b"%PDF swe")
    monkeypatch.setattr(documents.Path, "home", classmethod(lambda cls: home))
    return top


def test_find_matches_names_newest_first_and_skips_hidden_files_and_links(docs):
    found = documents.find("RESUME")
    assert sorted(f["name"] for f in found[:2]) == ["Krish Resume 2026.pdf", "swe resume.pdf"]
    assert [f["name"] for f in found][-1] == "Resume old.docx"
    assert len(found) == 3
    by_name = {f["name"]: f for f in found}
    assert by_name["Krish Resume 2026.pdf"]["path"] == "~/Documents/Jobs/Krish Resume 2026.pdf"
    assert by_name["swe resume.pdf"]["path"] == "~/Downloads/swe resume.pdf"
    assert set(found[0]) == {"name", "path", "size_kb", "modified"}
    assert [f["name"] for f in documents.find("resume 2026")] == ["Krish Resume 2026.pdf"]
    real, problem = documents.resolve("~/Downloads/swe resume.pdf")
    assert problem is None and real is not None and real.read_bytes() == b"%PDF swe"


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "~/Desktop/x.pdf",
        "~/Documents/../outside.pdf",
        "~/Documents/resume link.pdf",
        "~/Documents/.secret/resume.pdf",
        "~/Documents/missing.pdf",
        "~/Documents/",
        None,
    ],
)
def test_resolve_refuses_anything_but_a_real_documents_file(docs, path):
    real, problem = documents.resolve(path)
    assert real is None and problem


def test_resolve_takes_a_documents_file_and_refuses_one_too_big(docs, monkeypatch):
    real, problem = documents.resolve("~/Documents/Jobs/Krish Resume 2026.pdf")
    assert problem is None and real is not None and real.read_bytes() == b"%PDF new"
    monkeypatch.setattr(documents, "MAX_ATTACH_BYTES", 3)
    assert documents.resolve("~/Documents/Jobs/Krish Resume 2026.pdf")[0] is None


@pytest.mark.asyncio
async def test_the_toolkit_refuses_empty_or_long_queries(docs):
    kit = documents.DocumentsToolkit()
    assert (await kit.execute("find", {"query": "resume"}))["count"] == 3
    assert not (await kit.execute("find", {"query": " "}))["ok"]
    assert not (await kit.execute("find", {"query": "x" * 101}))["ok"]
    assert not (await kit.execute("open", {"query": "resume"}))["ok"]


# ── Gmail send_email with an attachment ──────────────────────────────────────


def test_build_raw_attaches_the_file():
    raw = build_raw("a@b.co", "Resume", "Here it is.", attachment=("Resume.pdf", b"%PDF-1"))
    message = email.message_from_bytes(base64.urlsafe_b64decode(raw), policy=email.policy.default)
    [part] = list(message.iter_attachments())
    assert part.get_filename() == "Resume.pdf" and part.get_content_type() == "application/pdf"
    assert part.get_content() == b"%PDF-1"


@pytest.mark.asyncio
async def test_send_email_card_names_the_file_and_the_send_attaches_it(docs):
    connector = _google()
    connector._authenticated = True
    with pytest.raises(UserConfirmationRequired) as card:
        await connector.send_email(
            "pal@example.com", "Resume", "Here it is.", "~/Documents/Jobs/Krish Resume 2026.pdf"
        )
    assert "Attached: Krish Resume 2026.pdf (1 KB)" in card.value.details
    with pytest.raises(ConnectorError):
        await connector.send_email("pal@example.com", "Resume", "Hi", "/etc/passwd")

    recorder = _Recorder(_json_ok({"id": "m1", "threadId": "t1"}))
    async with _wired(_google(), recorder) as live:
        await live.authenticate({"access_token": "g-tok"})
        sent = await live.send_email(
            "pal@example.com",
            "Resume",
            "Here it is.",
            "~/Documents/Jobs/Krish Resume 2026.pdf",
            user_confirmed=True,
        )
    # The result names the file, so the answer can say it went.
    assert sent["status"] == "sent" and sent["attached"] == "Krish Resume 2026.pdf"
    raw = base64.urlsafe_b64decode(json.loads(recorder.only().content)["raw"])
    message = email.message_from_bytes(raw, policy=email.policy.default)
    [part] = list(message.iter_attachments())
    assert part.get_filename() == "Krish Resume 2026.pdf" and part.get_content() == b"%PDF new"
