"""The agent team's summary is saved with the reply (blocking, streamed) and listed with the thread.

Why it exists: the Team card must survive a reload, and a turn with no team must store null.
"""

from __future__ import annotations

import json

import pytest

from tests.conftest import auth_headers, make_user
from tests.test_message_usage import UsageRuntime, _conversation, _parse_sse

TEAM = {
    "task_id": "t1",
    "status": "done",
    "cost_usd": 0.01,
    "subtasks": [{"id": "s1", "goal": "g", "tier": "cheap", "model": "m", "status": "passed", "attempts": 1}],
}


class TeamRuntime(UsageRuntime):
    def __init__(self, team):
        super().__init__()
        self._team = team

    async def chat(self, *a, **kw):
        response = await super().chat(*a, **kw)
        response.team = self._team
        return response

    async def stream_chat(self, *a, **kw):
        async for event in super().stream_chat(*a, **kw):
            if event["type"] == "done":
                event["data"]["team"] = self._team
            yield event


async def _thread_team(client, token, conv_id):
    thread = await client.get(f"/api/agent/conversations/{conv_id}", headers=auth_headers(token))
    return [m["team"] for m in thread.json()["messages"] if m["role"] == "assistant"]


@pytest.mark.asyncio
@pytest.mark.parametrize("team", [TEAM, None])
@pytest.mark.parametrize("path", ["messages", "messages/stream"])
async def test_team_summary_is_saved_and_returned(client, session_factory, path, team):
    _, token = await make_user(session_factory, f"team-{path[-6:]}-{bool(team)}@example.com")
    from api.routes import agent as agent_routes
    from main import app

    app.dependency_overrides[agent_routes.get_runtime] = lambda: TeamRuntime(team)
    try:
        conv_id = await _conversation(client, token)
        resp = await client.post(
            f"/api/agent/conversations/{conv_id}/{path}",
            json={"content": "hello"},
            headers=auth_headers(token),
        )
        assert resp.status_code in (200, 201)
        if path == "messages":
            saved = resp.json()["assistant_message"]
        else:
            saved = dict(_parse_sse(resp.text))["saved"]["assistant_message"]
        assert saved["team"] == team
        assert await _thread_team(client, token, conv_id) == [team]
    finally:
        app.dependency_overrides.pop(agent_routes.get_runtime, None)
