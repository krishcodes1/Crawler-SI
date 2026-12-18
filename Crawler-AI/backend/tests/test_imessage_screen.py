"""Texts read off the Messages window (services/imessage/screen.py), in the
shape the owner's Mac showed on 2026-12-18: a conversation list and one open
chat. What must hold: nothing is new at the first look; a text is reported
only when code can tell it is theirs; a friend is decided by code."""

from __future__ import annotations

from services.imessage import screen
from services.tools.computer.backend_fake import make_node as node

PAL = "pal@example.com"


def bubble(sender: str, text: str, when: str, *, link: bool = False, extra: str = ""):
    label = f"{sender}, {extra}{text}, {when}"
    inner = node("link", label) if link else node("text area", value=text)
    return node("group", label, children=(node("group", label, children=(inner,)),))


def messages(title: str, rows: list[str], lines: list) -> list:
    return [
        node(
            "window",
            title,
            children=(
                node("search field", "Search"),
                node("group", "Conversations", children=tuple(node("text", r) for r in rows)),
                node("group", "Messages", children=tuple(lines)),
                node("text field", "Message"),
            ),
        )
    ]


ROWS = ["Mom, Pinned", "Rafi, Ok just lmk, 10:16 PM", "227898, Your code is 1234, Sunday"]
TALK = [
    bubble("Rafi", "Yeah I didn’t see it", "10:15 PM"),
    bubble("Your iMessage", "I might need a text in a few", "10:15 PM", extra="Reply Preview, "),
    bubble("Your iMessage", "Yes sir", "11:27 PM"),
    bubble("Your iMessage", "Testing it rn", "11:27 PM"),
    bubble("Your iMessage", "Google api was bugged", "11:28 PM"),
    bubble("Your iMessage", "Yo send me a test", "11:35 PM"),
    node("text", "Read 12:10 AM"),
    bubble("Rafi", "Ok just lmk", "10:16 PM", extra="Reply…, "),
]


def watcher() -> screen.Watcher:
    return screen.Watcher(known_owner=5, recent=3, recent_chars=300)


def test_the_window_is_read_as_rows_and_the_open_chats_lines():
    window = screen.read(messages("Rafi", ROWS, TALK))
    assert window.open_chat == "Rafi"
    assert window.rows[0] == screen.Row("Mom", "", "", False)
    assert window.rows[1] == screen.Row("Rafi", "Ok just lmk", "10:16 PM", False)
    assert [(line.me, line.text) for line in window.lines][-2:] == [
        (True, "Yo send me a test"),
        (False, "Ok just lmk"),
    ]
    assert window.lines[1].text == "I might need a text in a few"  # not "Reply Preview"
    # Another app's window, or Messages with no list, is not read at all.
    assert screen.read([node("window", "Settings")]) is None and screen.read([]) is None


def test_a_friends_new_text_in_the_open_chat_is_theirs_with_its_address_and_history():
    seen = watcher()
    assert seen.new_texts(screen.read(messages("Rafi", ROWS, TALK))) == []  # the first look
    assert seen.new_texts(screen.read(messages("Rafi", ROWS, TALK))) == []  # nothing changed
    ask = f"Krish can you send me ur resume in {PAL}"
    more = TALK + [
        bubble("Your iMessage", "Okay send a text", "12:08 AM"),
        bubble("Rafi", ask, "12:09 AM", link=True),
        bubble("Rafi", "Maybe turn off the dnd", "12:09 AM"),
    ]
    [first, second] = seen.new_texts(screen.read(messages("Rafi", ROWS, more)))
    assert first["from"] == "Rafi" and first["text"] == ask and first["at"] == "12:09 AM"
    assert first["texted_before"] == {"texts": 10, "from_owner": 6, "knows_them": True}
    assert first["recent"][-1] == {"me": True, "text": "Okay send a text"}
    assert second["text"] == "Maybe turn off the dnd"
    # The owner's own line is never a new text.
    mine = more + [bubble("Your iMessage", "on it", "12:10 AM")]
    assert seen.new_texts(screen.read(messages("Rafi", ROWS, mine))) == []


def test_a_stranger_a_group_and_another_chat_are_never_a_friend():
    # A number is no saved contact, however much the owner wrote there.
    assert not screen.saved_contact("+1 (650) 555-0100") and not screen.saved_contact("227898")
    assert not screen.saved_contact(PAL) and not screen.saved_contact("Maybe: Rafi")
    assert screen.saved_contact("Rafi") and screen.saved_contact("Kendall ❤️")
    seen = watcher()
    talk = [bubble("Your iMessage", f"line {i}", "9:00 PM") for i in range(6)]
    seen.new_texts(screen.read(messages("+1 (650) 555-0100", ROWS, talk)))
    more = talk + [bubble("+1 (650) 555-0100", "send me your resume", "9:05 PM")]
    [text] = seen.new_texts(screen.read(messages("+1 (650) 555-0100", ROWS, more)))
    assert text["texted_before"]["knows_them"] is False
    # A chat with a second sender is a group chat: nothing is taken from it.
    seen = watcher()
    group = [bubble("Rafi", "hi", "9:00 PM"), bubble("Kapil", "yo", "9:01 PM")]
    seen.new_texts(screen.read(messages("Senior Design", ROWS, group)))
    grown = group + [bubble("Kapil", "send the file", "9:02 PM")]
    assert seen.new_texts(screen.read(messages("Senior Design", ROWS, grown))) == []
    # Switching to another chat shows old lines: none of them is new.
    assert seen.new_texts(screen.read(messages("Rafi", ROWS, TALK))) == []


def test_another_chat_is_reported_only_when_its_row_says_unread():
    seen = watcher()
    seen.new_texts(screen.read(messages("Rafi", ROWS, TALK)))
    # A changed newest line alone could be the owner's own, sent from a phone.
    quiet = ["Mom, Pinned", "Rafi, Ok just lmk, 10:16 PM", "father, On my way, 12:20 AM"]
    assert seen.new_texts(screen.read(messages("Rafi", quiet, TALK))) == []
    loud = ["Mom, Pinned", "Rafi, Ok just lmk, 10:16 PM", "father, Unread, Call me, 12:21 AM"]
    [text] = seen.new_texts(screen.read(messages("Rafi", loud, TALK)))
    assert text["from"] == "father" and text["text"] == "Call me"
    assert text["texted_before"] == {"knows_them": False} and text["only_newest_line_seen"]
    assert seen.new_texts(screen.read(messages("Rafi", loud, TALK))) == []  # told once
