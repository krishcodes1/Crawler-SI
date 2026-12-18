"""Which websites in the owner's own browser always need the owner's OK for
every step ("Use my browser", services/capabilities/my_browser.py), and which
ones send in the owner's name (mail, chat, social).

Why it exists: in the owner's real browser Crawler acts with the owner's
sign-ins, so a step on a bank, a card issuer, a broker, a crypto exchange, a
payment service, an email or identity provider, a password manager, a
government or health portal, or Crawler's own pages could move money, change
an account or approve Crawler's own cards. Every act on those sites keeps its
own approval card. One reviewed list, in one place, with its own test
(tests/test_sensitive_hosts.py).

How it decides: the built-in sensitive categories (banks, brokers, crypto,
government: services/site_rules/sensitive_sites.py) and the payment
processors, then the lists below, matched on the site's registrable domain
(``shop.chase.com`` is chase.com) or the exact host; then words a money,
health or government site carries in its name ("bank", "creditunion",
"crypto", "mychart", a ``.gov`` label...). An address that is not a public
host name (an IP address, ``localhost``, a single label, anything that is
not a host) counts as sensitive: Crawler's own UI and the owner's router
live there. A miss here costs the owner a card, never a payment: purchases
always stop at the checkout card and its spending limit, whatever the site.

Pure: no I/O. Connects to: services/agent/my_browser.py (``covers``).
"""

from __future__ import annotations

import ipaddress
import re
from typing import Optional

from services.security.lookalike import registrable_domain
from services.site_rules import sensitive_sites

# Whole sites. Google, Microsoft, Apple and Yahoo are listed by their
# account and mail hosts only (``_EXACT``): their search, store and news
# pages are ordinary sites.
_EMAIL_AND_IDENTITY = """
    gmail.com googlemail.com live.com outlook.com hotmail.com office.com office365.com
    microsoftonline.com icloud.com aol.com proton.me protonmail.com fastmail.com zoho.com gmx.com
    mail.com tutanota.com hey.com okta.com auth0.com onelogin.com duosecurity.com login.gov id.me
"""
_PASSWORD_MANAGERS = """
    1password.com 1password.ca 1password.eu lastpass.com bitwarden.com dashlane.com
    keepersecurity.com nordpass.com roboform.com enpass.io keepass.info
"""
_PAYMENTS_AND_CARDS = """
    paypal.com venmo.com cash.app zellepay.com stripe.com squareup.com wise.com klarna.com
    affirm.com afterpay.com payoneer.com remitly.com westernunion.com moneygram.com xoom.com
    worldremit.com skrill.com revolut.com americanexpress.com discover.com capitalone.com
    synchrony.com barclaycardus.com mastercard.com visa.com citicards.com creditkarma.com
    experian.com equifax.com transunion.com irs.gov
"""
_HEALTH = """
    mychart.org healthcare.gov medicare.gov cvs.com walgreens.com kaiserpermanente.org
    unitedhealthcare.com anthem.com aetna.com cigna.com humana.com bcbs.com zocdoc.com
    teladoc.com goodrx.com
"""
# Hosts by name only: their parent domains are ordinary sites.
_ACCOUNT = "an email or sign-in account"
_PAYMENT = "money or card payments"
_EXACT: dict[str, str] = {
    **dict.fromkeys(
        """accounts.google.com myaccount.google.com mail.google.com passwords.google.com
        admin.google.com account.microsoft.com login.microsoft.com account.live.com
        appleid.apple.com account.apple.com login.yahoo.com mail.yahoo.com""".split(),
        _ACCOUNT,
    ),
    **dict.fromkeys("pay.google.com payments.google.com pay.amazon.com".split(), _PAYMENT),
}
# Words a money, health or government site's own name carries.
_NAME_WORDS = re.compile(
    r"bank|banco|banque|creditunion|fcu\b|invest|broker|trading|crypto|bitcoin|wallet"
    r"|password|vault|mychart|patient|hospital|clinic|medical|pharmacy|insurance|taxes|irs\b",
    re.IGNORECASE,
)
# Labels that make a government address: example.gov, gov.uk, example.gc.ca.
_GOV_LABELS = frozenset({"gov", "mil", "gouv", "gob", "govt", "gc", "go"})
_HOST = re.compile(
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+"
)


def _domains(text: str) -> frozenset[str]:
    return frozenset(text.split())


def _category_domains() -> dict[str, str]:
    """registrable domain -> why, from the built-in sensitive categories."""
    out: dict[str, str] = {}
    for category in sensitive_sites.CATEGORIES:
        for pattern in category.sites:
            out[pattern.removeprefix("*.")] = category.label.lower()
    return out


_LISTS: tuple[tuple[str, frozenset[str]], ...] = (
    (_ACCOUNT, _domains(_EMAIL_AND_IDENTITY)),
    ("a password manager", _domains(_PASSWORD_MANAGERS)),
    (_PAYMENT, _domains(_PAYMENTS_AND_CARDS) | set(sensitive_sites.PAYMENT_PROCESSORS)),
    ("health records", _domains(_HEALTH)),
)
_BY_DOMAIN: dict[str, str] = {
    **_category_domains(),
    **{domain: why for why, domains in _LISTS for domain in domains},
}

# Sites where a step can send something in the owner's name: web mail, chat
# and social sites. On these, a send, post or reply keeps its card.
_SENDS_AS_OWNER = _domains(
    """
    gmail.com outlook.com live.com yahoo.com aol.com proton.me fastmail.com icloud.com
    telegram.org slack.com discord.com whatsapp.com messenger.com signal.org teams.microsoft.com
    facebook.com instagram.com x.com twitter.com linkedin.com reddit.com tiktok.com threads.net
    bsky.app mastodon.social pinterest.com tumblr.com nextdoor.com quora.com medium.com
    youtube.com snapchat.com wechat.com line.me zoom.us mail.google.com chat.google.com
    messages.google.com
    """
)


def host_name(host: object) -> Optional[str]:
    """*host* as a public host name (lower case, no trailing dot), or None
    when it is not one (an IP address, ``localhost``, a single label)."""
    if not isinstance(host, str):
        return None
    name = host.strip().rstrip(".").lower()
    try:
        ipaddress.ip_address(name.strip("[]"))
        return None
    except ValueError:
        pass
    if not _HOST.fullmatch(name) or name.endswith(".localhost") or name.endswith(".local"):
        return None
    return name


def sensitive_reason(host: object) -> Optional[str]:
    """Why every step on *host* needs the owner's OK ("banks and money
    accounts", "an email or sign-in account", "Crawler's own pages or this
    computer's network"...), or None for an ordinary site."""
    name = host_name(host)
    if name is None:
        return "Crawler's own pages or this computer's network"
    domain = registrable_domain(name)
    why = _EXACT.get(name) or _BY_DOMAIN.get(domain) or _BY_DOMAIN.get(name)
    if why:
        return why
    # A government label in the address's last two places, never its first:
    # example.gov, service.gov.uk, cra-arc.gc.ca (not go.com itself).
    labels = name.split(".")
    if any(label in _GOV_LABELS for label in labels[1:][-2:]):
        return "a government service"
    site = domain.split(".")[0]
    if (
        any(_NAME_WORDS.search(label) for label in labels[:-1])
        or site.startswith("pay")
        or site.endswith("pay")
    ):
        return "money, health or government"
    return None


def sends_as_owner(host: object) -> bool:
    """Whether a step on *host* can send something in the owner's name (web
    mail, chat, social sites)."""
    name = host_name(host)
    if name is None:
        return False
    return registrable_domain(name) in _SENDS_AS_OWNER or name in _SENDS_AS_OWNER
