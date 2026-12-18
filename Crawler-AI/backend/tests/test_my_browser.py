"""Tests for "Use my browser": the browser table, the active tab's address read
through a faked osascript (argument lists, never a shell), opening a page with
open -a, the default and installed browsers, the prices and order total a page
shows, the capability, and the owner-only picker route.

No test runs a real program or asks a real browser anything: tests/conftest.py
replaces ``my_browser.run`` and ``my_browser.default_app`` for every test, and
these tests put their own fakes in their place.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from services import capabilities
from services.capabilities import my_browser as capability
from services.capabilities.base import ReportContext
from services.tools.computer import my_browser
from tests.test_capabilities_api import guest, installation, owner  # noqa: F401


class Programs:
    """Records each program run, by its argument list, and answers it."""

    def __init__(self, answer: str = "") -> None:
        self.calls: list[list[str]] = []
        self.answer = answer

    def __call__(self, argv):
        self.calls.append(list(argv))
        return self.answer


def test_the_active_tab_is_read_with_osascript_and_an_argument_list(monkeypatch):
    programs = Programs("https://www.amazon.com/cart\nAmazon.com Shopping Cart\n")
    monkeypatch.setattr(my_browser, "run", programs)
    chrome = my_browser.by_key("chrome")
    assert my_browser.active_tab(chrome) == (
        "https://www.amazon.com/cart",
        "Amazon.com Shopping Cart",
    )
    [argv] = programs.calls
    assert argv[:2] == ["/usr/bin/osascript", "-e"]
    assert 'tell application "Google Chrome"' in argv[2]
    assert "active tab of front window" in argv[2]
    safari = my_browser.by_key("safari")
    my_browser.active_tab(safari)
    assert "URL of front document" in programs.calls[-1][2]


def test_no_answer_means_the_address_is_unknown(monkeypatch):
    monkeypatch.setattr(my_browser, "run", Programs(""))
    assert my_browser.active_tab(my_browser.by_key("arc")) is None

    def denied(argv):
        raise RuntimeError("Not authorized to send Apple events to Arc.")

    monkeypatch.setattr(my_browser, "run", denied)
    assert my_browser.active_tab(my_browser.by_key("arc")) is None


def test_a_page_opens_in_a_new_tab_with_open_a(monkeypatch):
    programs = Programs()
    monkeypatch.setattr(my_browser, "run", programs)
    my_browser.open_url(my_browser.by_key("brave"), "https://www.opentable.com/s?term=sushi")
    assert programs.calls == [
        ["/usr/bin/open", "-a", "Brave Browser", "https://www.opentable.com/s?term=sushi"]
    ]


def test_arc_opens_a_page_as_an_ordinary_tab_with_the_address_as_an_argument(monkeypatch):
    # ``open -a Arc`` lands in a "Little Arc" window Arc's scripting does not
    # list, so the address read afterwards was another window's.
    programs = Programs()
    monkeypatch.setattr(my_browser, "run", programs)
    url = "https://mail.google.com/mail/u/0/#inbox"
    my_browser.open_url(my_browser.by_key("arc"), url)
    [argv] = programs.calls
    assert argv[0] == my_browser.OSASCRIPT and argv[-1] == url
    assert "make new tab" in argv[2] and url not in argv[2]


def test_arc_falls_back_to_open_a_when_it_has_no_window(monkeypatch):
    calls: list[list[str]] = []

    def run(argv):
        calls.append(list(argv))
        if argv[0] == my_browser.OSASCRIPT:
            raise RuntimeError("no window")
        return ""

    monkeypatch.setattr(my_browser, "run", run)
    my_browser.open_url(my_browser.by_key("arc"), "https://example.com/")
    assert calls[-1] == ["/usr/bin/open", "-a", "Arc", "https://example.com/"]


def test_a_tab_is_the_window_in_front_only_when_their_titles_agree():
    assert my_browser.same_page("Amazon Cart", "Amazon Cart - Google Chrome")
    assert my_browser.same_page("Gmail", "gmail")
    assert my_browser.same_page("", "Anything") and my_browser.same_page("Anything", "")
    assert not my_browser.same_page("My bot chat", "Gmail")


@pytest.mark.parametrize(
    "url",
    [
        "",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://",
        "https://user:pw@example.com",
        "https://example.com/a b",
        "-a Terminal",
        None,
    ],
)
def test_only_plain_web_addresses_are_opened(monkeypatch, url):
    programs = Programs()
    monkeypatch.setattr(my_browser, "run", programs)
    with pytest.raises(ValueError):
        my_browser.open_url(my_browser.by_key("chrome"), url)
    assert programs.calls == []


def test_the_default_browser_and_the_installed_ones(monkeypatch):
    monkeypatch.setattr(my_browser, "default_app", lambda: "Arc")
    assert my_browser.resolve("default").key == "arc"
    assert my_browser.resolve("safari").key == "safari"
    assert my_browser.resolve("netscape").key == "arc"
    monkeypatch.setattr(my_browser, "default_app", lambda: "Firefox")
    assert my_browser.resolve("default") is None
    present = {"/Applications/Google Chrome.app", "/Applications/Safari.app"}
    assert [b.key for b in my_browser.installed(lambda path: path in present)] == [
        "chrome",
        "safari",
    ]
    assert my_browser.by_app("google chrome").key == "chrome"
    assert my_browser.by_app("Finder") is None


def test_the_order_total_and_items_come_from_the_page():
    lines = my_browser.money_lines(
        [
            "Shopping Cart",
            "Kindle Paperwhite $149.99",
            "USB-C cable $9.99",
            "Subtotal (2 items): $159.98",
            "Shipping & handling: $0.00",
            "Estimated tax: $13.20",
            "Order total:",
            "$173.18",
            "Place your order",
        ]
    )
    assert my_browser.total_usd(lines) == Decimal("173.18")
    assert my_browser.order_items(lines) == ["Kindle Paperwhite $149.99", "USB-C cable $9.99"]
    assert my_browser.order_total(my_browser.money_lines(["Subtotal $5.00"])) is None
    assert my_browser.total_usd(my_browser.money_lines(["Total: €20,00"])) is None


def test_the_capability_is_a_mac_only_switch_off_by_default():
    cap = capabilities.get("my_browser")
    assert cap.default_enabled is False and cap.risk == "high"
    assert cap.tools == () and cap.requires == ("computer_control",)
    assert capabilities.settings_defaults("my_browser") == {"browser": "default"}

    def ctx(**kw):
        return ReportContext(telegram_configured=False, browser_installed=False, **kw)

    assert capability.availability(ctx(in_container=False, platform="darwin")).available
    assert not capability.availability(ctx(in_container=False, platform="win32")).available
    assert not capability.availability(ctx(in_container=True, platform="darwin")).available
    assert "move the mouse" in cap.description.lower()


@pytest.mark.asyncio
async def test_the_picker_lists_installed_browsers_for_the_owner_only(
    client,
    owner,  # noqa: F811
    guest,  # noqa: F811
    monkeypatch,
):
    headers, _ = owner
    monkeypatch.setattr(my_browser, "installed", lambda: [my_browser.by_key("arc")])
    monkeypatch.setattr(my_browser, "default_app", lambda: "Arc")
    answer = await client.get("/api/capabilities/my_browser/browsers", headers=headers)
    assert answer.status_code == 200
    assert answer.json() == {"browsers": [{"key": "arc", "label": "Arc"}], "default": "arc"}
    refused = await client.get("/api/capabilities/my_browser/browsers", headers=guest)
    assert refused.status_code == 403
    stored = await client.put(
        "/api/capabilities/my_browser/settings",
        json={"settings": {"browser": "safari"}},
        headers=headers,
    )
    assert stored.status_code == 200
    row = next(c for c in stored.json()["capabilities"] if c["key"] == "my_browser")
    assert row["settings"] == {"browser": "safari"}
