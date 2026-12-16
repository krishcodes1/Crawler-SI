"""Resolves the OAuth client id (and, for Google, the client secret) a
connector's sign-in uses, and the fixed redirect URI the broker sends.

Why it exists: client ids and secrets must never live in source code. They
come from the ``Settings`` attributes an ``OAuthSpec`` names
(``GOOGLE_OAUTH_CLIENT_ID``, ...), loaded from the environment or
backend/.env. Google's pair can also be pasted by the owner on the Apps
page: services.installation stores it encrypted and hands it here
(``set_app_client``), and the environment still wins when it sets the client
id. One resolver gives the broker routes a single "not configured" error
that says how to set it up.

Connects ``core.config.settings`` to ``services/connectors/oauth.py``. Talks
to no external service.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlsplit

from core import config
from services.connectors.definition import OAuthSpec

# Providers whose client pair the owner can paste in the app (Apps page).
APP_SETTABLE_PROVIDERS = frozenset({"google"})


class OAuthNotConfigured(Exception):
    """A client id or secret the provider needs is empty on this server.

    The message says how to set it up (in the app where the app can, else
    the environment variable to set) and is safe to show to the user (it
    never contains a value).
    """

    def __init__(self, setting: str, label: str = "", *, in_app: bool = False) -> None:
        self.setting = setting
        who = f"{label} sign-in" if label else "Sign-in"
        if in_app:
            message = (
                f"{who} is not set up yet. The owner can set it up on the Apps page "
                f"(or set {setting} in backend/.env)."
            )
        else:
            message = (
                f"{who} is not configured on this server. The owner must set "
                f"{setting} in backend/.env and restart."
            )
        super().__init__(message)


@dataclass(frozen=True)
class OAuthClient:
    """The public client id and, when the provider needs one, the secret.

    ``repr`` never shows the secret, so logging the object is harmless.
    """

    client_id: str
    client_secret: str = field(default="", repr=False)


# The pairs the owner saved in the app, by provider. Filled by
# services.installation at startup and on every change; single process, like
# the installation cache.
_app_clients: dict[str, OAuthClient] = {}


def set_app_client(provider: str, client: Optional[OAuthClient]) -> None:
    """Use *client* for *provider* when the environment sets no client id;
    None forgets it."""
    if client is None:
        _app_clients.pop(provider, None)
    else:
        _app_clients[provider] = client


def _setting(name: str) -> str:
    return str(getattr(config.settings, name, "") or "").strip()


def resolve_client(spec: OAuthSpec, *, label: str = "") -> OAuthClient:
    """The client pair for *spec*: the environment's when it sets the client
    id (read from Settings at call time), else the pair saved in the app.

    Raises ``OAuthNotConfigured`` naming the first empty setting: the client
    id always, and the secret only when the spec names a secret setting.
    """
    if not spec.client_id_setting:
        raise OAuthNotConfigured("the OAuth client id setting", label)
    client_id = _setting(spec.client_id_setting)
    if not client_id:
        stored = _app_clients.get(spec.provider)
        if stored is not None:
            return stored
        raise OAuthNotConfigured(
            spec.client_id_setting, label, in_app=spec.provider in APP_SETTABLE_PROVIDERS
        )
    secret = ""
    if spec.client_secret_setting:
        secret = _setting(spec.client_secret_setting)
        if not secret:
            raise OAuthNotConfigured(spec.client_secret_setting, label)
    return OAuthClient(client_id=client_id, client_secret=secret)


def client_source(spec: OAuthSpec) -> Optional[str]:
    """Where ``resolve_client(spec)`` gets its pair: "env", "app", or None
    when it would raise."""
    try:
        resolve_client(spec)
    except OAuthNotConfigured:
        return None
    return "env" if _setting(spec.client_id_setting) else "app"


def redirect_uri(provider: str) -> str:
    """The exact redirect URI registered with the provider.

    Built only from ``OAUTH_REDIRECT_BASE`` (validated as an origin at
    boot) and the provider segment, never from the incoming request, so a
    forged Host header cannot redirect a code elsewhere.
    """
    base = str(config.settings.OAUTH_REDIRECT_BASE).rstrip("/")
    return f"{base}/api/oauth/callback/{provider}"


def redirect_base_is_loopback() -> bool:
    """True when ``OAUTH_REDIRECT_BASE`` names this machine (``localhost``,
    a ``*.localhost`` name, or a loopback address such as 127.0.0.1).

    A provider can only send a loopback redirect to a browser on the same
    machine as the server, so such a flow cannot be finished by someone
    else. A shared server with a routable base needs the browser binding
    cookie instead (``services/connectors/oauth.py``).
    """
    host = (urlsplit(str(config.settings.OAUTH_REDIRECT_BASE)).hostname or "").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
