"""Tests for the computer toolkit's browser mode ("Use my browser") over the fake
desktop: the page-only outline (controls with their state, headings, prices
near controls, each once, capped with a "more below" note), the browser asked
once to show its pages (AXManualAccessibility on the Mac backend), the active
tab's address read through a faked osascript, open_url, the web facts a card
and the runtime's policy read (host, checkout total and items), and the live
checks before input (the tab still on the same site, the order total unchanged).

Nothing here reaches a real browser or desktop: ``my_browser.run`` is replaced
by a recorder and the backend is the in-memory fake.
"""

from __future__ import annotations

import pytest

from services.tools.computer import my_browser
from services.tools.computer.backend_fake import FakeApp, FakeBackend, FakeWindow, make_node
from services.tools.computer.outline import WEB_MAX_CHARS
from services.tools.computer.toolkit import CARD_KEY, ComputerToolkit
from tests.test_computer_backend_mac import make_desk

U1 = "11111111-1111-4111-8111-111111111111"
CHROME = "Google Chrome"


class Tab:
    """Answers the osascript question with the tab's address and title, and
    records every program run."""

    def __init__(self, url: str = "https://www.amazon.com/cart", title: str = "Amazon Cart"):
        self.url, self.title = url, title
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[0] == my_browser.OSASCRIPT:
            return f"{self.url}\n{self.title}\n" if self.url else ""
        return ""


@pytest.fixture
def tab(monkeypatch):
    found = Tab()
    monkeypatch.setattr(my_browser, "run", found)
    return found


def cart_page(total: str = "$173.18", extra=()) -> tuple:
    return (
        make_node("toolbar", children=(make_node("button", "Back", handle="back"),)),
        make_node("text field", "Address and search bar", handle="omnibox"),
        make_node(
            "web area",
            "Amazon.com Shopping Cart",
            children=(
                make_node("heading", "Shopping Cart"),
                make_node("link", "Kindle Paperwhite", handle="item-link"),
                make_node("link", "Kindle Paperwhite", handle="item-link-2"),
                make_node(
                    "group",
                    children=(
                        make_node("text", "Kindle Paperwhite $149.99"),
                        make_node("checkbox", "This is a gift", handle="gift", value="off"),
                        make_node("button", "Delete", handle="delete"),
                    ),
                ),
                make_node("text", "A very long paragraph about returns. " * 10),
                make_node("text field", "Password", handle="pw", secure=True, value="hunter2"),
                make_node("text", "Order total:"),
                make_node("text", total),
                make_node("button", "Place your order", handle="place"),
                make_node("button", "Add to Cart", handle="add"),
                *extra,
            ),
        ),
    )


def chrome_desktop(nodes=None) -> FakeBackend:
    return FakeBackend(
        [
            FakeApp(CHROME, 301, [FakeWindow("Amazon Cart - Google Chrome", nodes or cart_page())]),
            FakeApp("Calendar", 302, [FakeWindow("Week", (make_node("button", "Today"),))]),
        ],
        frontmost=CHROME,
        focused="omnibox",
    )


def kit(fake: FakeBackend) -> ComputerToolkit:
    return ComputerToolkit(fake, cancel_flag=lambda uid: False)


def ref(result, needle: str) -> str:
    line = next(line for line in result["outline"] if needle in line)
    return line.split("[ref=")[1].split("]")[0]


async def observe(toolkit, browser=CHROME):
    return await toolkit.execute("observe", {"action": "outline"}, user_id=U1, browser=browser)


# ── the page-only outline ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_outline_is_the_page_only_small_and_deduplicated(tab):
    fake = chrome_desktop()
    seen = await observe(kit(fake))
    lines = "\n".join(seen["outline"])
    assert seen["ok"] and seen["browser"] == "Chrome" and seen["url"] == tab.url
    assert '"Back"' not in lines and "Address and search bar" not in lines
    assert '- heading "Shopping Cart"' in lines
    assert lines.count('"Kindle Paperwhite"') == 1
    assert '"Kindle Paperwhite $149.99"' in lines
    assert 'checkbox "This is a gift"' in lines and 'value="off"' in lines
    assert "returns" not in lines
    assert "hunter2" not in lines and "value=[redacted]" in lines
    assert all("  -" not in line for line in seen["outline"])  # flat
    # The browser was asked once to show its pages, and nothing was sent.
    assert fake.web_enabled == [CHROME]
    assert fake.events == []
    assert [c[0] for c in tab.calls] == [my_browser.OSASCRIPT]


@pytest.mark.asyncio
async def test_a_long_page_is_capped_with_a_note_to_scroll(tab):
    many = tuple(make_node("button", f"Size option number {i}") for i in range(600))
    fake = chrome_desktop(cart_page(extra=many))
    seen = await observe(kit(fake))
    assert seen["truncated"] is True
    assert sum(len(line) + 1 for line in seen["outline"]) <= WEB_MAX_CHARS
    assert "scroll down" in seen["note"]


@pytest.mark.asyncio
async def test_without_the_switch_the_browser_is_outlined_as_any_app(tab):
    fake = chrome_desktop()
    seen = await observe(kit(fake), browser=None)
    assert "browser" not in seen and fake.web_enabled == [] and tab.calls == []
    assert any('"Back"' in line for line in seen["outline"])


@pytest.mark.asyncio
async def test_an_unreadable_address_is_said_and_kept_unknown(monkeypatch):
    monkeypatch.setattr(my_browser, "run", Tab(url=""))
    seen = await observe(kit(chrome_desktop()))
    assert seen["url"] == "" and "Automation" in seen["note"]


def test_the_mac_backend_asks_a_browser_once_to_show_its_pages():
    desk = make_desk()
    desk.backend.enable_web_access("Safari")
    desk.backend.enable_web_access("Safari")
    asked = [call for call in desk.ax.set_calls if call[1] == "AXManualAccessibility"]
    assert asked == [("safari-app", "AXManualAccessibility", True)]
    # A browser that refuses the first switch is asked with the older one.
    other = make_desk()
    other.ax.apps[202].set_results["AXManualAccessibility"] = -25205
    other.backend.enable_web_access("Safari")
    assert [c[1] for c in other.ax.set_calls] == [
        "AXManualAccessibility",
        "AXEnhancedUserInterface",
    ]


# ── what a card knows ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_bind_adds_the_site_and_for_an_order_its_total_and_items(tab):
    toolkit = kit(chrome_desktop())
    seen = await observe(toolkit)
    plain = toolkit.bind(
        {"action": "click", "ref": ref(seen, '"Delete"')}, user_id=U1, browser=CHROME
    )
    page = plain[CARD_KEY]["web"]
    assert page["host"] == "www.amazon.com" and page["browser"] == CHROME
    assert "checkout" not in page
    order = toolkit.bind(
        {"action": "click", "ref": ref(seen, '"Place your order"')}, user_id=U1, browser=CHROME
    )
    checkout = order[CARD_KEY]["web"]["checkout"]
    assert checkout["amount_usd"] == "173.18" and checkout["total"] == "$173.18"
    assert checkout["items"] == ["Kindle Paperwhite $149.99"]
    assert checkout["priced"] is True and len(checkout["id"]) == 16
    sentence = toolkit.describe(order, user_id=U1)
    assert sentence.startswith("Place this order on www.amazon.com in Chrome: total $173.18")
    cart = toolkit.bind(
        {"action": "click", "ref": ref(seen, '"Add to Cart"')}, user_id=U1, browser=CHROME
    )
    assert "checkout" not in cart[CARD_KEY]["web"]
    enter = toolkit.bind({"action": "key", "keys": "enter"}, user_id=U1, browser=CHROME)
    assert enter[CARD_KEY]["web"]["checkout"]["words"] == "Place your order"
    # Without the switch a card knows nothing of the web.
    assert (
        "web" not in toolkit.bind({"action": "scroll", "direction": "down"}, user_id=U1)[CARD_KEY]
    )


# ── acting ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_open_url_opens_a_new_tab_in_the_chosen_browser_only(tab):
    fake = chrome_desktop()
    toolkit = kit(fake)
    refused = await toolkit.execute(
        "act", {"action": "open_url", "url": "https://www.opentable.com"}, user_id=U1, approved=True
    )
    assert refused["refused"] and refused["rule"] == "my_browser_off"
    assert tab.calls == []
    params = toolkit.bind(
        {"action": "open_url", "url": "https://www.opentable.com"}, user_id=U1, browser=CHROME
    )
    assert params[CARD_KEY]["web"]["host"] == "www.opentable.com"
    done = await toolkit.execute("act", params, user_id=U1, approved=True, browser=CHROME)
    assert done["ok"], done
    assert ["/usr/bin/open", "-a", CHROME, "https://www.opentable.com"] in tab.calls
    assert done["then"]["browser"] == "Chrome"
    bad = await toolkit.execute(
        "act", {"action": "open_url", "url": "file:///etc/hosts"}, user_id=U1, browser=CHROME
    )
    assert bad["ok"] is False and "http" in bad["error"]


@pytest.mark.asyncio
async def test_an_act_stops_when_the_tab_moved_to_another_site(tab):
    fake = chrome_desktop()
    toolkit = kit(fake)
    seen = await observe(toolkit)
    params = toolkit.bind(
        {"action": "click", "ref": ref(seen, '"Delete"')}, user_id=U1, browser=CHROME
    )
    tab.url = "https://www.chase.com/login"
    done = await toolkit.execute("act", params, user_id=U1, approved=True, browser=CHROME)
    assert done["refused"] and done["rule"] == "page_changed"
    assert fake.events == []


@pytest.mark.asyncio
async def test_an_approved_order_stops_when_the_total_changed(tab):
    fake = chrome_desktop()
    toolkit = kit(fake)
    seen = await observe(toolkit)
    params = toolkit.bind(
        {"action": "click", "ref": ref(seen, '"Place your order"')}, user_id=U1, browser=CHROME
    )
    fake.apps[CHROME].windows[0] = FakeWindow("Amazon Cart - Google Chrome", cart_page("$999.00"))
    # The same elements stay (the ref still resolves); only the total moved.
    done = await toolkit.execute("act", params, user_id=U1, approved=True, browser=CHROME)
    assert done["refused"] and done["rule"] == "order_changed"
    assert fake.events == []
    fake.apps[CHROME].windows[0] = FakeWindow("Amazon Cart - Google Chrome", cart_page())
    placed = await toolkit.execute("act", params, user_id=U1, approved=True, browser=CHROME)
    assert placed["ok"], placed
    assert fake.events == [("click", "place", False)]


@pytest.mark.asyncio
async def test_a_window_the_browsers_scripting_does_not_list_has_no_address(tab):
    # A "Little Arc" window or a pop-up in front: scripting still answers with
    # the main window's tab (another site). Its address is not this window's,
    # so the site is unknown and every step keeps its card.
    fake = chrome_desktop()
    fake.apps[CHROME].windows[0].title = "Gmail"
    seen = await observe(kit(fake))
    assert seen["ok"] and seen["url"] == ""


@pytest.mark.asyncio
async def test_a_choice_in_an_open_menu_is_named_and_stays_on_its_page(tab, monkeypatch):
    # 2026-12-18, Resy's time picker: the menu items have no name, only a value
    # ("6:00 PM"), and while the menu is open Chrome does not answer its
    # scripting. The card said "Click the menu item in Google Chrome" and the
    # site was unknown, so the step asked. Now the choice is called by what it
    # shows and the page is the one read a moment ago, in the same window.
    from services.agent import my_browser as policy
    from services.tools.computer import toolkit as toolkit_module

    tab.url, tab.title = "https://resy.com/cities/new-york-ny/venues/bhatti-indian-grill", "Amazon Cart"
    menu = make_node("menu", children=(make_node("menu item", handle="six", value="6:00 PM"),))
    fake = chrome_desktop(cart_page(extra=(make_node("pop up button", "Time", handle="time"), menu)))
    toolkit = kit(fake)
    await observe(toolkit)

    def busy(argv):
        raise TimeoutError("the browser is showing a menu")

    monkeypatch.setattr(my_browser, "run", busy)
    seen = await observe(toolkit)
    choice = ref(seen, '"6:00 PM"')
    params = {"action": "click", "ref": choice}
    assert toolkit.describe(params, user_id=U1) == 'Click "6:00 PM" in Google Chrome'
    bound = toolkit.bind(params, user_id=U1, browser=CHROME)
    assert bound[CARD_KEY]["target"]["name"] == "6:00 PM"
    assert bound[CARD_KEY]["web"]["host"] == "resy.com" and policy.covers(bound)

    # Not once the moment has passed, and never for another window.
    monkeypatch.setattr(toolkit_module, "MENU_PAGE_SECONDS", 0.0)
    await observe(toolkit)
    stale = toolkit.bind(params, user_id=U1, browser=CHROME)
    assert stale[CARD_KEY]["web"]["host"] == "" and not policy.covers(stale)
    # A box's own text is never its name: only a choice is called by its value.
    typed = make_node("text field", handle="box", value="my secret note")
    assert toolkit_module._called(typed) == ""
