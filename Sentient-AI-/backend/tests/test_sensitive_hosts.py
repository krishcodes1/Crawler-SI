"""Tests for the sensitive-site list of "Use my browser": every step on a bank,
card issuer, broker, crypto, payment, email or sign-in, password manager,
government, health or local address keeps its card; ordinary shops and
booking sites do not; web mail, chat and social sites are known as sites that
send in the owner's name.
"""

from __future__ import annotations

import pytest

from services.security.sensitive_hosts import host_name, sends_as_owner, sensitive_reason


@pytest.mark.parametrize(
    "host",
    [
        "www.chase.com",
        "secure.bankofamerica.com",
        "www.americanexpress.com",
        "www.paypal.com",
        "venmo.com",
        "www.coinbase.com",
        "www.fidelity.com",
        "mail.google.com",
        "accounts.google.com",
        "pay.google.com",
        "appleid.apple.com",
        "outlook.live.com",
        "login.microsoftonline.com",
        "my.1password.com",
        "vault.bitwarden.com",
        "www.irs.gov",
        "www.gov.uk",
        "www.tax.service.gov.uk",
        "mychart.example-health.org",
        "www.mysmallbank.com",
        "localhost",
        "127.0.0.1",
        "[::1]",
        "crawler.localhost",
        "router",
        "",
        None,
    ],
)
def test_sensitive_sites_keep_a_card_for_every_step(host):
    assert sensitive_reason(host)


@pytest.mark.parametrize(
    "host",
    [
        "www.amazon.com",
        "www.opentable.com",
        "www.google.com",
        "www.apple.com",
        "www.target.com",
        "www.bestbuy.com",
        "www.airbnb.com",
        "go.com",
        "news.yahoo.com",
    ],
)
def test_ordinary_sites_are_not_sensitive(host):
    assert sensitive_reason(host) is None


def test_web_mail_chat_and_social_sites_send_as_the_owner():
    for host in (
        "mail.google.com",
        "web.telegram.org",
        "app.slack.com",
        "x.com",
        "www.facebook.com",
    ):
        assert sends_as_owner(host), host
    for host in ("www.amazon.com", "localhost", None):
        assert not sends_as_owner(host), host


def test_host_name_takes_only_public_host_names():
    assert host_name("WWW.Amazon.com.") == "www.amazon.com"
    for bad in ("10.0.0.1", "localhost", "a b.com", "printer.local", 7):
        assert host_name(bad) is None
