"""Declares the "site_api" capability behind site_api.discover.

Why it exists: reverse-api-engineer starts its own AI agent and browser on the
owner's computer and spends their model credit, so it is its own switch, off by
default, high risk, an approval card every run, and only offered where it is
installed and Crawler runs directly on the computer (services/tools/site_api.py).
"""

from __future__ import annotations

from services.capabilities.base import Availability, Capability, ReportContext


def availability(ctx: ReportContext) -> Availability:
    if ctx.in_container:
        return Availability(
            False,
            "Not available in this environment (container). It works when Crawler runs directly on your computer.",
        )
    if not ctx.site_api_installed:
        return Availability(
            False,
            "reverse-api-engineer is not installed. Install it with: uv tool install reverse-api-engineer",
        )
    return Availability(True)


CAPABILITY = Capability(
    key="site_api",
    label="Find a site's API",
    description=(
        "When a site's pages read empty, reverse-api-engineer opens the site in a separate browser, "
        "finds the data API its pages use, and Crawler reads that API instead. It never runs the "
        "code it writes, and every run asks you first."
    ),
    tools=("site_api.",),
    default_enabled=False,
    risk="high",
    when_denied="Finding a site's API is turned off. You can turn it on in Settings → Permissions.",
    availability=availability,
)
