"""browser.act click by point (x, y in CSS pixels of the viewport, the grid of
the model's page screenshot): the element at the point is judged exactly as a
ref click on it, an unresolvable point gets a card, and a point off the
viewport is an error. Fake site over TLS in headless Chromium, as
test_browser_act.
"""

from __future__ import annotations

import base64
import io

import pytest
from PIL import Image

from services.agent.app_approvals import errand_covers
from services.tools.browser.act import CARD_KEY
from services.tools.browser.checkout.markers import USE_CHECKOUT_MESSAGE
from services.tools.browser.session import VIEWPORT
from tests import test_browser_act as _act_tests
from tests.fakesite.pages import SAVED_CARD_LEAD
from tests.test_browser_act import (
    EN,
    USER,
    card_for,
    fake_kit,
    live_page,
    on_public_host,
    read,
    ref_of,
    refused,
    remember,
    settled,
    unasked,
)

kits = _act_tests.kits
page_at = _act_tests.page_at


def fixed(left: int, top: int, width: int, height: int) -> str:
    return f"position:fixed;left:{left}px;top:{top}px;width:{width}px;height:{height}px"


SEATS = (
    EN + "<h1>Pick your seats</h1><p id=picked>No seat yet</p>"
    f'<svg style="{fixed(100, 200, 400, 200)}"><rect x="20" y="20" width="30" height="30" role="button" '
    'aria-label="Seat F12" style="cursor:pointer" '
    "onclick=\"document.getElementById('picked').textContent = 'Seat F12 picked'\"></rect></svg>"
    f'<iframe style="{fixed(600, 400, 200, 100)};border:0" srcdoc="<button style=\'{fixed(10, 10, 80, 30)}\' '
    "onclick='this.textContent=&quot;Taken&quot;'>Seat A1</button>\"></iframe>"
)
F12 = (135, 235)  # the rect's centre: 100 + 20 + 15, 200 + 20 + 15
A1 = (650, 425)  # the frame's button: 600 + 10 + 40, 400 + 10 + 15


@pytest.mark.asyncio
async def test_a_point_on_a_harmless_control_is_judged_and_run_like_its_ref(
    kits, fakesite_tls, page_at
):
    before = await read(kits, "open", url=fakesite_tls.url(page_at("/p-seats", SEATS, "Seats")))
    by_point = await card_for(kits, "click", x=F12[0], y=F12[1])
    by_ref = await card_for(kits, "click", ref=ref_of(before, '- button "Seat F12"'))
    for key in ("errand", "quiet", "target"):
        assert by_point[CARD_KEY].get(key) == by_ref[CARD_KEY].get(key), (key, by_point, by_ref)
    assert by_point[CARD_KEY]["errand"] is True and errand_covers(on_public_host(by_point))
    assert kits[1].approval_image(by_point, user_id=USER)  # the card's picture, point boxed
    sentence = kits[1].describe(by_point, user_id=USER)
    assert sentence.startswith("Click the spot marked on the picture on "), sentence
    done = await unasked(kits, by_point)
    assert done["ok"] is True and done["did"].startswith('Clicked "Seat F12"'), done
    assert any("Seat F12 picked" in line for line in done["outline"]), done["outline"]


@pytest.mark.asyncio
async def test_a_point_inside_a_frame_is_followed_into_it(kits, fakesite_tls, page_at):
    await read(kits, "open", url=fakesite_tls.url(page_at("/p-seats-frame", SEATS, "Seats")))
    card = await card_for(kits, "click", x=A1[0], y=A1[1])
    assert card[CARD_KEY]["errand"] is True and card[CARD_KEY]["target"]["words"] == "Seat A1", card
    done = await unasked(kits, card)
    assert done["ok"] is True and done["did"].startswith('Clicked "Seat A1"'), done


ORDER_STEPS = [
    # A script button worded as a booking, nothing to pay on screen: a card.
    (
        EN + "<h1>Showtimes</h1>"
        f'<button type=button style="{fixed(100, 300, 160, 40)}" '
        "onclick=\"fetch('/api/book', {method: 'POST'})\">Book now</button>",
        '- button "Book now"',
    ),
    # The order button next to the card on file and the total: refused.
    (
        SAVED_CARD_LEAD + '<form method="post" action="/place-order">'
        f'<button type="submit" style="{fixed(100, 300, 160, 40)}">Place order</button></form>',
        '- button "Place order"',
    ),
]


@pytest.mark.parametrize("body, prefix", ORDER_STEPS, ids=["book", "place-order"])
@pytest.mark.asyncio
async def test_a_point_on_an_order_button_gets_what_its_ref_gets(
    kits, fakesite_tls, page_at, body, prefix
):
    before = await read(kits, "open", url=fakesite_tls.url(page_at("/p-order", body, "Order")))
    by_point = await card_for(kits, "click", x=180, y=320)
    by_ref = await card_for(kits, "click", ref=ref_of(before, prefix))
    assert by_point.get("rule") == by_ref.get("rule"), (by_point, by_ref)
    if by_ref.get("refused"):
        assert refused(by_point, "use_checkout")["error"] == USE_CHECKOUT_MESSAGE
    else:
        page, ref_page = by_point[CARD_KEY], by_ref[CARD_KEY]
        assert page["errand"] is ref_page["errand"] is False and page["quiet"] is False, page
        assert page.get("money") == ref_page.get("money"), (page, ref_page)
        assert not errand_covers(on_public_host(by_point))


CLOSED = (
    EN + "<h1>Checkout</h1>"
    f'<x-pay style="display:block;{fixed(100, 300, 200, 60)}"></x-pay>'
    "<script>customElements.define('x-pay', class extends HTMLElement { constructor() { super(); "
    "this.attachShadow({mode: 'closed'}).innerHTML = '<button style=\"width:200px;height:60px\">Go</button>'; "
    "} });</script>"
)


@pytest.mark.asyncio
async def test_a_point_nothing_can_be_judged_at_gets_a_card(kits, fakesite_tls, page_at):
    await read(kits, "open", url=fakesite_tls.url(page_at("/p-closed", CLOSED, "Checkout")))
    card = await card_for(kits, "click", x=200, y=330)
    assert card.get("refused") is None, card
    assert card[CARD_KEY]["errand"] is False and card[CARD_KEY]["quiet"] is False
    assert not errand_covers(on_public_host(card))
    # Run unasked anyway (a forged mark), it is refused: unknown is never safe.
    refused(await unasked(kits, card), "outline_changed")
    await settled(kits)


@pytest.mark.parametrize(
    "params",
    [
        {"x": VIEWPORT["width"], "y": 10},
        {"x": 10, "y": -1},
        {"x": 10},
        {"x": "10", "y": 10},
        {"x": 10, "y": 10, "ref": "e1"},
    ],
)
def test_a_point_off_the_viewport_or_half_given_is_an_error(params):
    kit, _sessions, memory = fake_kit()
    remember(memory)
    refused(kit.precheck({"action": "click", **params}, user_id=USER), "invalid_arguments")
    assert kit.precheck({"action": "click", "x": 10, "y": 10}, user_id=USER) is None


@pytest.mark.asyncio
async def test_the_models_page_screenshot_is_the_viewport_in_css_pixels(
    kits, fakesite_tls, page_at
):
    await read(kits, "open", url=fakesite_tls.url(page_at("/p-shot", SEATS, "Seats")))
    shot = await read(kits, "screenshot", for_model=True)
    image = Image.open(io.BytesIO(base64.b64decode(shot["image"].split(",", 1)[1])))
    assert image.size == (VIEWPORT["width"], VIEWPORT["height"])
    assert (await live_page(kits)).viewport_size == VIEWPORT
