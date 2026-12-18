"""settle() waits for load, then asks the page to quiesce, and never raises.

Why it exists: the quiesce wait is what stops Playwright's positional refs
from going stale under lazy-loaded content between an observe and an
approved act (the stale_ref / re-snapshot loop on shopping pages). The
timing of the in-page MutationObserver needs a real browser, so this
locks the two properties that matter without one: the wiring (load then a
bounded quiesce) and the fail-open contract (settle must never raise, so a
page it cannot ask is simply read as-is).
"""

from __future__ import annotations

import asyncio

from services.tools.browser import _shared


class _QuietPage:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    async def wait_for_load_state(self, state: str, timeout: int) -> None:
        self.calls.append(("load", state))

    async def evaluate(self, script: str, arg: object) -> object:
        self.calls.append(("eval", arg))
        return True


class _RaisingPage:
    async def wait_for_load_state(self, state: str, timeout: int) -> None:
        raise _shared.PlaywrightError("navigated away")

    async def evaluate(self, script: str, arg: object) -> object:
        raise RuntimeError("execution context was destroyed")


def test_settle_waits_for_load_then_bounded_quiesce() -> None:
    page = _QuietPage()
    asyncio.run(_shared.settle(page))
    assert [kind for kind, _ in page.calls] == ["load", "eval"]
    arg = dict(page.calls[1][1])  # type: ignore[arg-type]
    # bounded both ways so a lazy page is read eventually, never hung forever
    assert arg["idle"] > 0
    assert arg["cap"] >= arg["idle"]


def test_settle_never_raises_when_the_page_cannot_be_asked() -> None:
    # Both waits failing (a navigation, a destroyed context) must not
    # propagate: settle always lets the act that called it proceed.
    asyncio.run(_shared.settle(_RaisingPage()))
