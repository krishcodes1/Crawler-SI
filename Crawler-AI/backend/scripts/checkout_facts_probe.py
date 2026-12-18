#!/usr/bin/env python3
"""Read-only probe: run Crawler's real checkout detector against a live,
logged-in page, in Crawler's own browser profile.

It opens the owner's persistent profile the exact way the app does
(`playwright_launcher`: same egress proxy, same service-worker block), lets
you drive to any real review/checkout page signed in as yourself, and then
prints what `collect_checkout_facts` + `classify_facts` read off it: the
total, the saved card it found, the one order button, and whether the page
would be paid with the card on file, with the vault's card, or not at all.

It NEVER submits, approves, presses an order button, or opens the vault.
There is no such code path here; it only reads the page. Stop it with `q`.

Run (from the backend dir, with the venv active, and with the Crawler app
QUIT so the profile is not locked):

    python scripts/checkout_facts_probe.py

ponytail: reuses the production launch + detector wholesale; the only new
code is the headed loop and the printout.
"""
from __future__ import annotations

import asyncio
import sys
from decimal import Decimal
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from services.platform import current  # noqa: E402
from services.platform.base import PROFILES_DIR_NAME  # noqa: E402
from services.tools.browser.checkout.amounts import fmt_usd, usd  # noqa: E402
from services.tools.browser.checkout.facts import (  # noqa: E402
    classify_facts,
    collect_checkout_facts,
)
from services.tools.browser.checkout.toolkit import _method, _on_file_label  # noqa: E402
from services.tools.browser.session import VIEWPORT, playwright_launcher  # noqa: E402

_BIG = Decimal(10) ** 9  # caps bypassed: we are testing detection, not limits


def _profile_dir() -> str:
    """The one real profile on disk (the logged-in one), by inspection, so
    no owner user id has to be guessed. Errors loudly if there is not
    exactly one."""
    root = current().data_dir() / PROFILES_DIR_NAME
    profiles = [p for p in root.glob("*") if p.is_dir()]
    if len(profiles) != 1:
        raise SystemExit(
            f"Expected exactly one profile under {root}, found {len(profiles)}: "
            f"{[p.name for p in profiles]}. Pass the right one by editing _profile_dir()."
        )
    return str(profiles[0])


def _fmt_total(total) -> str:
    dollars = usd(total)
    return f"${fmt_usd(dollars)}" if dollars is not None else repr(total)


async def _report(page) -> None:
    facts = await collect_checkout_facts(page)
    verdict = classify_facts(
        facts,
        expected_merchant=facts.host,  # merchant guard bypassed on purpose
        model_amount=None,
        per_purchase_cap=_BIG,
        per_day_cap=_BIG,
        spent_today=Decimal(0),
    )
    method = _method(facts)

    print("\n" + "─" * 70)
    print(f"PAGE: {facts.url}")
    print(f"  host={facts.host}  scheme={facts.scheme}  title={facts.title[:60]!r}")
    print(f"  total={_fmt_total(facts.total)}  totals_seen={facts.totals_seen}")
    if len(facts.totals) > 1:
        print(f"  !! {len(facts.totals)} distinct totals -> ambiguous_total")
    print(f"  items={len(facts.items)} {list(facts.items)[:4]}")
    cf = "none" if facts.card_fields is None else f"present ({len(facts.card_fields.refs)} field refs)"
    print(f"  card_fields={cf}")
    print(f"  saved_payment={facts.saved_payment}  saved_card={facts.saved_card!r}")
    print(f"  stray_card_fields={facts.stray_card_fields!r}")
    print(f"  order_buttons={facts.order_buttons}  submit_ref={facts.submit_ref}")
    tgt = facts.submit_target.action if facts.submit_target is not None else None
    print(f"  submit_to={tgt}")
    print(f"  outline_digest={facts.outline_digest[:12]}…")
    print("  ── detector ──")
    print(f"  method={method!r}  (card=vault typed, on_file=shop charges saved card, None=cannot pay here)")
    if verdict is None:
        if method == "on_file":
            print(f"  >>> ON-FILE: one approval -> one press. card says: {_on_file_label(facts)}")
        elif method == "card":
            print("  >>> CARD-FIELDS: the vault's card would be typed, then one submit.")
        else:
            print("  >>> PAYABLE but method is None (unexpected — inspect facts above).")
    else:
        rule, message = verdict
        print(f"  >>> NOT PAYABLE (detection): {rule}")
        print(f"      {message}")
    print("  (caps and merchant match are NOT evaluated here — detection only.)")


async def main() -> None:
    profile = _profile_dir()
    print(f"Opening profile: {profile}")
    print("Quit the Crawler AI app first if this hangs or errors (profile lock).")
    try:
        context = await playwright_launcher(
            headless=False,
            channel=current().browser_channel(),
            user_data_dir=profile,
            viewport=dict(VIEWPORT),
        )
    except Exception as exc:  # noqa: BLE001 - a locked/broken profile is the common case; say so
        raise SystemExit(
            f"Could not open the profile ({type(exc).__name__}: {str(exc)[:200]}).\n"
            "Most often this means the Crawler AI app is running and holds the "
            "profile — quit it and try again."
        )

    loop = asyncio.get_event_loop()
    try:
        print("\nBrowser open. Sign in and navigate to a real review/checkout page.")
        while True:
            ans = await loop.run_in_executor(
                None, input, "\n[Enter] scan open page(s)  ·  [q] quit > "
            )
            if ans.strip().lower() == "q":
                break
            pages = [p for p in context.pages if p.url.startswith(("http://", "https://"))]
            if not pages:
                print("No http(s) page open yet — navigate to the checkout page first.")
                continue
            for page in pages:
                try:
                    await _report(page)
                except Exception as exc:  # noqa: BLE001 - one bad tab must not end the loop
                    print(f"  (could not read {page.url[:80]}: {type(exc).__name__}: {str(exc)[:160]})")
    finally:
        # Same teardown the session manager uses: context, then its driver,
        # then the egress proxy.
        try:
            await context.close()
        except Exception:  # noqa: BLE001
            pass
        pw = getattr(context, "_crawler_playwright", None)
        if pw is not None:
            try:
                await pw.stop()
            except Exception:  # noqa: BLE001
                pass
        proxy = getattr(context, "_crawler_proxy", None)
        if proxy is not None:
            await proxy.close()
        print("Closed.")


if __name__ == "__main__":
    asyncio.run(main())
