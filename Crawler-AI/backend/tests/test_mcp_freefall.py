"""Tests for the one loopback MCP address: Freefall's server on
http://127.0.0.1:8766/mcp is reached only with the FREEFALL_MCP switch on and a
32+ character bearer token; any other loopback URL, a missing or short token,
or the switch off is still refused by the SSRF check before a socket opens.

Why it exists: the SSRF check refusing loopback is what stops an MCP connector
from probing services on the Crawler computer; this exception must not widen.
"""

from __future__ import annotations

import pytest

from core.config import settings
from services.mcp.client import FREEFALL_MCP_URL, HttpMCPTransport, MCPError, is_local_freefall
from tests.test_mcp_dns_pinning import JSONRPC_OK, RecordingBackend

TOKEN = {"Authorization": "Bearer " + "a" * 64}


@pytest.fixture
def freefall_on(monkeypatch):
    monkeypatch.setattr(settings, "FREEFALL_MCP", True, raising=False)


@pytest.mark.parametrize(
    "url,headers",
    [
        (FREEFALL_MCP_URL, {}),
        (FREEFALL_MCP_URL, {"Authorization": "Bearer short"}),
        (FREEFALL_MCP_URL, {"Authorization": "Basic " + "a" * 64}),
        (FREEFALL_MCP_URL, {**TOKEN, "authorization": "Bearer " + "b" * 64}),
        ("http://127.0.0.1:5433/mcp", TOKEN),
        ("http://127.0.0.1:8766/admin", TOKEN),
        ("http://localhost:8766/mcp", TOKEN),
        (FREEFALL_MCP_URL + "?x=1", TOKEN),
    ],
)
def test_only_freefall_with_a_token_is_let_through(freefall_on, url, headers):
    assert is_local_freefall(url, headers) is False


def test_freefall_with_a_token_is_let_through(freefall_on):
    assert is_local_freefall(FREEFALL_MCP_URL, TOKEN) is True


def test_switch_off_refuses_freefall(monkeypatch):
    monkeypatch.setattr(settings, "FREEFALL_MCP", False, raising=False)
    assert is_local_freefall(FREEFALL_MCP_URL, TOKEN) is False


@pytest.mark.asyncio
async def test_freefall_round_trips_to_loopback(freefall_on):
    backend = RecordingBackend(JSONRPC_OK)
    transport = HttpMCPTransport(FREEFALL_MCP_URL, headers=TOKEN, network_backend=backend)
    try:
        assert await transport.request("tools/list", {}) == {"tools": []}
    finally:
        await transport.close()
    assert backend.dialled == [("127.0.0.1", 8766)]


@pytest.mark.asyncio
async def test_other_loopback_port_never_reaches_the_socket(freefall_on):
    backend = RecordingBackend(JSONRPC_OK)
    transport = HttpMCPTransport("http://127.0.0.1:5433/mcp", headers=TOKEN, network_backend=backend)
    try:
        with pytest.raises(MCPError, match="SSRF"):
            await transport.request("tools/list", {})
    finally:
        await transport.close()
    assert backend.dialled == []
