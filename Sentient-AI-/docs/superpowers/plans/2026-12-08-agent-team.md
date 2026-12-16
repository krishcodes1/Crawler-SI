# Agent Team Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A request that benefits from it is split by a master into checked sub-tasks run by cheaper workers, verified by a checker, and answered only when master and checker both approve (spec: `docs/superpowers/specs/2026-12-08-agent-team-design.md`).

**Architecture:** A code-run pipeline in `backend/services/agent/team/`, entered at the top of `AgentRuntime.chat()`. Workers and the checker are ordinary `chat(team_member=True)` turns under a `WorkerFence` (an `UnattendedRun` that records writes as proposals). Checked proposals run through one scripted `_run_turn`, so every existing gate applies unchanged.

**Tech Stack:** Python 3.12 / FastAPI / SQLAlchemy / alembic, pytest (in-memory SQLite), React + Vite + vitest.

**Conventions (all tasks):**
- Backend commands run from `Sentient-AI-/backend` with `/Users/krish/CrawlerAI/venv/bin/python -m pytest`.
- Frontend commands run from `Sentient-AI-/frontend` with `npx vitest run <file>` and `npx tsc --noEmit`.
- Every new module starts with the repo's docstring style: what it does, then "Why it exists:".
- Commit only the files the task names (`git add <paths>`), never `git add -A`. End commit messages with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Test doubles: copy the `ScriptedProvider` / `RecordingAudit` / `use_provider` pattern from `tests/test_mcp_pin_runtime.py`.

**Spec deltas settled while planning** (already written into the spec):
- workers only get tools `services/automation/fence.classify_tool` calls `read` or `write`; browser, desktop, memory, MCP and tools.find never reach a worker;
- errand runs (`origin` starting `errand:`) always go direct (no team), so no device lock is needed;
- checked proposals are applied **before** the reply is written, so the reply states what ran and what waits for approval;
- a user message of fewer than 8 words goes direct with no triage call.

---

## File map

| File | Responsibility |
|---|---|
| `backend/services/capabilities/agent_team.py` (new) | the `agent_team` capability and its settings defaults |
| `backend/services/capabilities/__init__.py` | register it and its settings |
| `backend/services/installation.py` | accept string settings (model names) where the default is a string |
| `backend/api/routes/capabilities.py` | the patch schema accepts strings |
| `backend/services/agent/team/__init__.py` (new) | package marker, exports `run_team`, `TeamSettings` |
| `backend/services/agent/team/plan.py` (new) | parse triage and plan JSON, validate, order |
| `backend/services/agent/team/tiers.py` (new) | tier → model, cheap defaults, failover memory |
| `backend/services/agent/team/prompts.py` (new) | every fixed prompt the team uses |
| `backend/services/agent/team/fence.py` (new) | `WorkerFence`, `Proposal` |
| `backend/services/agent/team/scripted.py` (new) | `ScriptedProvider` for the apply turn |
| `backend/services/agent/team/budget.py` (new) | `TeamBudget`: the USD pool |
| `backend/services/agent/team/orchestrator.py` (new) | `run_team`: triage, plan, workers, checks, apply, reply |
| `backend/services/agent/unattended.py` | team wording in refusals; attended taint skip |
| `backend/services/agent/runtime.py` | `team_member`, `scripted`, `taint_seed` on `chat`; proposal capture; team hook; `AgentResponse.team/cost_usd`; done event |
| `backend/models/conversation.py`, `backend/alembic/versions/0038_message_team.py` (new) | `messages.team` JSON |
| `backend/api/routes/agent.py` | persist and return `team` |
| `backend/services/notifications/progress.py` | fixed progress phrases for team events |
| `backend/main.py` | wire `use_team_settings` |
| `frontend/src/types/index.ts`, `frontend/src/services/api.ts` | `TeamSummary`, stream events, string settings |
| `frontend/src/components/TeamCard.tsx` (new) | the Team card under a reply |
| `frontend/src/pages/Chat.tsx` | live team state on the streaming bubble |
| `frontend/src/components/CapabilitySettings.tsx` | `agent_team` fields incl. text inputs |
| `docs/CODE-MAP.md`, `README.md` | document it |

---

### Task 1: `agent_team` capability with string settings

**Files:**
- Create: `backend/services/capabilities/agent_team.py`
- Modify: `backend/services/capabilities/__init__.py` (REGISTRY ~line 91, `_SETTINGS_DEFAULTS` ~line 170)
- Modify: `backend/services/installation.py:393-440` (`set_capability_settings`)
- Modify: `backend/api/routes/capabilities.py:71-74` (`CapabilitySettingsPatch`)
- Test: `backend/tests/test_agent_team_capability.py`

- [ ] **Step 1: Write the failing tests**

```python
"""The agent_team capability: on by default, low risk, and its settings —
two budgets in cents and three model overrides that are strings."""

import uuid

import pytest

from services.capabilities import REGISTRY, settings_defaults
from services.capabilities.agent_team import KEY, TEAM_SETTINGS_DEFAULTS


def test_capability_is_registered_on_by_default():
    cap = next(c for c in REGISTRY if c.key == KEY)
    assert cap.default_enabled is True
    assert cap.risk == "low"
    assert cap.tools == ()


def test_settings_defaults():
    assert settings_defaults(KEY) == TEAM_SETTINGS_DEFAULTS == {
        "live_limit_cents": 25,
        "background_limit_cents": 15,
        "cheap_model": "",
        "standard_model": "",
        "strong_model": "",
    }


@pytest.mark.asyncio
async def test_model_override_is_stored_as_text(installation_service, owner_id):
    merged = await installation_service.set_capability_settings(
        KEY, {"cheap_model": "claude-haiku-4-5"}, actor_id=owner_id
    )
    assert merged["cheap_model"] == "claude-haiku-4-5"
    merged = await installation_service.set_capability_settings(
        KEY, {"cheap_model": ""}, actor_id=owner_id
    )
    assert merged["cheap_model"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [5, "a b", "x" * 101, "rm;-rf"])
async def test_model_override_refuses_bad_text(installation_service, owner_id, bad):
    with pytest.raises(ValueError):
        await installation_service.set_capability_settings(
            KEY, {"cheap_model": bad}, actor_id=owner_id
        )


@pytest.mark.asyncio
async def test_a_number_setting_still_refuses_text(installation_service, owner_id):
    with pytest.raises(ValueError):
        await installation_service.set_capability_settings(
            KEY, {"live_limit_cents": "25"}, actor_id=owner_id
        )
```

Find the existing fixtures for an `InstallationService` and an owner id (grep `set_capability_settings` in `tests/`); reuse them under the names above or rename the parameters to match.

- [ ] **Step 2: Run to verify failure**

Run: `/Users/krish/CrawlerAI/venv/bin/python -m pytest tests/test_agent_team_capability.py -v`
Expected: FAIL, `ModuleNotFoundError: services.capabilities.agent_team`.

- [ ] **Step 3: Implement**

`backend/services/capabilities/agent_team.py`:

```python
"""Declares the "agent_team" capability: let a master model split a bigger
request into sub-tasks for cheaper worker models, have a checker verify each
part, and answer only when both approve.

Why it exists: one model doing a five-part request in one pass drops parts
and costs strong-model rates for easy steps. The switch and its budgets
belong under Settings → Permissions with the other spending caps. A policy
switch, not a toolkit: it claims no tools; the runtime reads it each turn
(AgentRuntime.use_team_settings).
"""

from __future__ import annotations

from services.capabilities.base import Capability

KEY = "agent_team"

# Budgets in cents for one team task; model overrides "" mean automatic.
TEAM_SETTINGS_DEFAULTS = {
    "live_limit_cents": 25,
    "background_limit_cents": 15,
    "cheap_model": "",
    "standard_model": "",
    "strong_model": "",
}

CAPABILITY = Capability(
    key=KEY,
    label="Split bigger requests across a checked team",
    description=(
        "For a request with several parts, a lead model plans the parts, cheaper models do "
        "them, and a checker verifies each one before you get an answer. Changes still need "
        "your OK as usual."
    ),
    tools=(),
    default_enabled=True,
    risk="low",
    when_denied="Every request is answered by one model, since the checked team is turned off.",
)
```

In `services/capabilities/__init__.py`: import `agent_team` with the other imports, add `agent_team.CAPABILITY` to `REGISTRY` and `agent_team.KEY: agent_team.TEAM_SETTINGS_DEFAULTS` to `_SETTINGS_DEFAULTS`.

In `installation.set_capability_settings`, split the validation by the default's type (keep the existing number rule word for word for number settings):

```python
        _MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{0,100}$")  # module level
        ...
        bad = sorted(
            str(k)
            for k, v in patch.items()
            if (
                not (isinstance(v, str) and _MODEL_RE.fullmatch(v))
                if isinstance(defaults[k], str)
                else (
                    isinstance(v, bool)
                    or not isinstance(v, (int, float))
                    or v != v
                    or not (SETTING_MIN <= v <= SETTING_MAX)
                    or v != int(v)
                )
            )
        )
```

For a string setting refused, raise `ValueError(f"{key}: a model name uses letters, digits and . _ : / - only, up to 100 characters.")` instead of `settings_out_of_bounds_message` (check string keys first). Strip whitespace before storing strings.

In `api/routes/capabilities.py`: `settings: dict[str, StrictInt | StrictFloat | StrictStr]` (import `StrictStr` from pydantic).

- [ ] **Step 4: Run tests**

Run: `/Users/krish/CrawlerAI/venv/bin/python -m pytest tests/test_agent_team_capability.py tests/ -k "capabilit or installation" -q`
Expected: all PASS (the registry test that lists every capability may need `agent_team` added to its expected set; update it).

- [ ] **Step 5: Commit**

```bash
git add backend/services/capabilities/agent_team.py backend/services/capabilities/__init__.py backend/services/installation.py backend/api/routes/capabilities.py backend/tests/test_agent_team_capability.py
git commit -m "feat(team): agent_team capability with budget and model settings"
```

---

### Task 2: Plan parsing and validation (`team/plan.py`)

**Files:**
- Create: `backend/services/agent/team/__init__.py` (empty docstring module for now)
- Create: `backend/services/agent/team/plan.py`
- Test: `backend/tests/test_team_plan.py`

- [ ] **Step 1: Write the failing tests**

```python
"""Parsing the master's triage and plan replies (services/agent/team/plan.py)."""

import pytest

from services.agent.team.plan import PlanError, Subtask, order, parse_plan, parse_triage

OFFERED = ["web.search", "web.read", "canvas.get_upcoming", "reminders.create", "browser.act"]


def allowed(name: str) -> bool:
    return not name.startswith("browser.")


def plan(*subtasks):
    import json

    return json.dumps({"subtasks": list(subtasks)})


def st(id="s1", goal="Find the due dates", tools=("canvas.get_upcoming",), tier="cheap", after=()):
    return {"id": id, "goal": goal, "tools": list(tools), "tier": tier, "after": list(after)}


@pytest.mark.parametrize(
    "text,expected",
    [
        ('{"mode":"team","reason":"three parts"}', "team"),
        ('```json\n{"mode": "team"}\n```', "team"),
        ('{"mode":"direct"}', "direct"),
        ("no json here", "direct"),
        ('{"mode":"TEAM"}', "direct"),
    ],
)
def test_parse_triage(text, expected):
    assert parse_triage(text) == expected


def test_a_valid_plan_parses():
    got = parse_plan(plan(st(), st(id="s2", tools=("reminders.create",), after=("s1",))), OFFERED, allowed)
    assert got == [
        Subtask("s1", "Find the due dates", ("canvas.get_upcoming",), "cheap", ()),
        Subtask("s2", "Find the due dates", ("reminders.create",), "cheap", ("s1",)),
    ]


def test_prose_around_the_json_is_ignored():
    assert parse_plan("Here is the plan:\n" + plan(st()) + "\nDone.", OFFERED, allowed)[0].id == "s1"


@pytest.mark.parametrize(
    "bad,needle",
    [
        ([], "1 to 5"),
        ([st(id=f"s{i}") for i in range(1, 7)], "1 to 5"),
        ([st(id="x1")], "id"),
        ([st(), st()], "twice"),
        ([st(goal="")], "goal"),
        ([st(goal="g" * 601)], "goal"),
        ([st(tools=("gmail.send",))], "gmail.send"),
        ([st(tools=("browser.act",))], "browser.act"),
        ([st(tier="huge")], "tier"),
        ([st(after=("s2",)), st(id="s2")], "after"),
        ([st(after=("s1",))], "after"),
    ],
)
def test_invalid_plans_say_why(bad, needle):
    with pytest.raises(PlanError) as err:
        parse_plan(plan(*bad), OFFERED, allowed)
    assert needle in str(err.value)


def test_not_json_is_a_plan_error():
    with pytest.raises(PlanError):
        parse_plan("I will just answer.", OFFERED, allowed)


def test_order_groups_into_waves():
    subtasks = parse_plan(
        plan(st(), st(id="s2"), st(id="s3", after=("s1", "s2"))), OFFERED, allowed
    )
    assert [[s.id for s in wave] for wave in order(subtasks)] == [["s1", "s2"], ["s3"]]
```

- [ ] **Step 2: Run to verify failure**

Run: `/Users/krish/CrawlerAI/venv/bin/python -m pytest tests/test_team_plan.py -q`
Expected: FAIL, module not found.

- [ ] **Step 3: Implement**

`backend/services/agent/team/plan.py`:

```python
"""Reads the master's two JSON replies: the triage ("direct" or "team") and
the plan (1 to 5 sub-tasks, each with a goal, its tools, a model tier and
the sub-tasks it waits for), and refuses a plan that breaks a rule.

Why it exists: the plan comes from a model, so nothing in it is trusted.
Every rule that keeps a worker inside the turn's own tools is checked here,
in code, before any worker starts; the problems come back as one message
the master can repair from.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable

TIERS = ("cheap", "standard", "strong")
MAX_SUBTASKS = 5
MAX_GOAL_CHARS = 600
_ID_RE = re.compile(r"^s[1-5]$")


class PlanError(ValueError):
    """Every problem with a plan, one per line (the repair call quotes it)."""


@dataclass(frozen=True)
class Subtask:
    id: str
    goal: str
    tools: tuple[str, ...]
    tier: str
    after: tuple[str, ...] = ()


def first_object(text: str) -> Any:
    start = text.find("{")
    if start < 0:
        raise PlanError("The reply has no JSON object.")
    try:
        value, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError as exc:
        raise PlanError(f"The JSON is not valid: {exc.msg}.") from None
    return value


def parse_triage(text: str) -> str:
    """'team' only for a reply whose JSON says exactly {"mode": "team"}."""
    try:
        value = first_object(text)
    except PlanError:
        return "direct"
    return "team" if isinstance(value, dict) and value.get("mode") == "team" else "direct"


def parse_plan(
    text: str, offered: Iterable[str], allowed: Callable[[str], bool]
) -> list[Subtask]:
    """The plan's sub-tasks, or PlanError listing every broken rule.
    *offered* is the turn's tool names; *allowed* says whether a worker may
    hold a tool (the background fence's classification)."""
    value = first_object(text)
    raw = value.get("subtasks") if isinstance(value, dict) else None
    if not isinstance(raw, list) or not (1 <= len(raw) <= MAX_SUBTASKS):
        raise PlanError(f"A plan has 1 to {MAX_SUBTASKS} sub-tasks under \"subtasks\".")
    offered_set = set(offered)
    problems: list[str] = []
    seen: list[str] = []
    out: list[Subtask] = []
    for n, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            problems.append(f"Sub-task {n} is not an object.")
            continue
        sid = item.get("id")
        if not isinstance(sid, str) or not _ID_RE.fullmatch(sid):
            problems.append(f"Sub-task {n}: id must be s1 to s5.")
            continue
        if sid in seen:
            problems.append(f"{sid} is used twice.")
            continue
        goal = item.get("goal")
        if not isinstance(goal, str) or not goal.strip() or len(goal) > MAX_GOAL_CHARS:
            problems.append(f"{sid}: goal must be 1 to {MAX_GOAL_CHARS} characters.")
        tools = item.get("tools", [])
        if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
            problems.append(f"{sid}: tools must be a list of tool names.")
            tools = []
        for tool in tools:
            if tool not in offered_set or not allowed(tool):
                problems.append(f"{sid}: {tool} is not a tool a sub-task may use.")
        tier = item.get("tier")
        if tier not in TIERS:
            problems.append(f"{sid}: tier must be one of {', '.join(TIERS)}.")
        after = item.get("after", [])
        if not isinstance(after, list) or any(a not in seen for a in after):
            problems.append(f"{sid}: after may only name earlier sub-tasks.")
            after = []
        seen.append(sid)
        out.append(
            Subtask(sid, (goal or "").strip(), tuple(dict.fromkeys(tools)), str(tier), tuple(after))
        )
    if problems:
        raise PlanError("\n".join(problems))
    return out


def order(subtasks: list[Subtask]) -> list[list[Subtask]]:
    """Waves: each wave's sub-tasks wait only for earlier waves. ``after``
    names only earlier ids (parse_plan), so this always terminates."""
    done: set[str] = set()
    waves: list[list[Subtask]] = []
    left = list(subtasks)
    while left:
        wave = [s for s in left if set(s.after) <= done]
        waves.append(wave)
        done.update(s.id for s in wave)
        left = [s for s in left if s.id not in done]
    return waves
```

- [ ] **Step 4: Run tests** — `... -m pytest tests/test_team_plan.py -q` → PASS.
- [ ] **Step 5: Commit** — `git add backend/services/agent/team/__init__.py backend/services/agent/team/plan.py backend/tests/test_team_plan.py && git commit -m "feat(team): parse and validate the master's plan"`

---

### Task 3: Tiers and budget (`team/tiers.py`, `team/budget.py`)

**Files:**
- Create: `backend/services/agent/team/tiers.py`, `backend/services/agent/team/budget.py`
- Test: `backend/tests/test_team_tiers_budget.py`

- [ ] **Step 1: Failing tests**

```python
from services.agent.team.budget import TeamBudget
from services.agent.team.tiers import Tiers, bump


def test_cheap_uses_the_provider_default_and_others_the_chat_model():
    t = Tiers("anthropic", "claude-opus-4-8", {})
    assert t.model("cheap") == "claude-haiku-4-5"
    assert t.model("standard") == t.model("strong") == "claude-opus-4-8"


def test_ollama_and_unknown_providers_stay_on_the_chat_model():
    assert Tiers("ollama", "llama3", {}).model("cheap") == "llama3"
    assert Tiers("mistral", "mistral-large", {}).model("cheap") == "mistral-large"


def test_overrides_win_and_blank_means_automatic():
    t = Tiers("openai", "gpt-6", {"cheap_model": "", "strong_model": "gpt-6-pro"})
    assert t.model("cheap") == "gpt-6-luna"
    assert t.model("strong") == "gpt-6-pro"


def test_a_failed_model_falls_back_to_the_chat_model():
    t = Tiers("gemini", "gemini-3.1-pro", {})
    t.mark_failed("gemini-3.1-flash-lite")
    assert t.model("cheap") == "gemini-3.1-pro"
    t.mark_failed("gemini-3.1-pro")  # the chat model is never marked failed
    assert t.model("cheap") == "gemini-3.1-pro"


def test_bump():
    assert bump("cheap") == "standard" and bump("standard") == "strong" and bump("strong") == "strong"


def test_budget_reserve_and_shares():
    b = TeamBudget(total_usd=0.20)
    assert b.reserve_usd == 0.05
    assert round(b.share(4), 4) == 0.0375  # (0.20 - 0.05) / 4
    b.spend(0.10)
    assert round(b.left, 4) == 0.10
    assert b.can_start_work() is True
    b.spend(0.06)
    assert b.can_start_work() is False  # only the reserve is left
    assert b.left > 0
```

- [ ] **Step 2: Run** → FAIL (module missing).

- [ ] **Step 3: Implement**

`tiers.py`:

```python
"""Which model each team tier uses: "cheap" is the provider's small model
(or the owner's override), "standard" and "strong" are the chat's own model
unless overridden. Always the chat's provider, so no new key is needed and
a local Ollama install stays local.

Why it exists: the point of a team is to do easy parts on a cheap model.
A cheap default the provider refuses is remembered for the rest of the task
(mark_failed), so a missing model costs one failed call, not the task.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

# Checked against services/usage/pricing.py: every one is priced there.
CHEAP_DEFAULTS = {
    "anthropic": "claude-haiku-4-5",
    "openai": "gpt-6-luna",
    "gemini": "gemini-3.1-flash-lite",
    "deepseek": "deepseek-flash",
    "groq": "openai/gpt-oss-120b",
}
_BUMP = {"cheap": "standard", "standard": "strong", "strong": "strong"}


def bump(tier: str) -> str:
    return _BUMP.get(tier, "strong")


@dataclass
class Tiers:
    provider: str
    chat_model: str
    overrides: Mapping[str, str]
    failed: set[str] = field(default_factory=set)

    def model(self, tier: str) -> str:
        override = str(self.overrides.get(f"{tier}_model") or "").strip()
        if override and override not in self.failed:
            return override
        if tier == "cheap":
            default = CHEAP_DEFAULTS.get(self.provider)
            if default and default not in self.failed:
                return default
        return self.chat_model

    def mark_failed(self, model: str) -> None:
        if model != self.chat_model:
            self.failed.add(model)
```

`budget.py`:

```python
"""The USD pool of one team task: a quarter is held back for checking and
writing the answer; the rest is shared among the workers.

Why it exists: a team makes many model calls, and the owner's limit
(Settings → Permissions → agent_team) is for the whole task, not per call.
"""

from __future__ import annotations

from dataclasses import dataclass

RESERVE = 0.25


@dataclass
class TeamBudget:
    total_usd: float
    spent_usd: float = 0.0

    @property
    def reserve_usd(self) -> float:
        return self.total_usd * RESERVE

    @property
    def left(self) -> float:
        return max(0.0, self.total_usd - self.spent_usd)

    def spend(self, usd: float) -> None:
        self.spent_usd += max(0.0, usd)

    def can_start_work(self) -> bool:
        """Whether a worker may start: something beyond the reserve is left."""
        return self.left > self.reserve_usd

    def share(self, workers_left: int) -> float:
        """One worker's limit: what is left beyond the reserve, split evenly
        (an earlier worker's unspent share returns to the pool)."""
        return max(0.0, self.left - self.reserve_usd) / max(1, workers_left)
```

- [ ] **Step 4: Run** → PASS. **Step 5: Commit** `feat(team): model tiers and the task budget`.

---

### Task 4: Prompts (`team/prompts.py`)

**Files:** Create `backend/services/agent/team/prompts.py`; Test `backend/tests/test_team_prompts.py`.

- [ ] **Step 1: Failing test**

```python
from services.agent.team import prompts


def test_every_prompt_is_fixed_text_with_its_json_shape():
    assert '"mode"' in prompts.TRIAGE_SYSTEM
    assert '"subtasks"' in prompts.PLAN_SYSTEM and "s1" in prompts.PLAN_SYSTEM
    assert '"verdict"' in prompts.CHECKER_INSTRUCTIONS and '"proposals"' in prompts.CHECKER_INSTRUCTIONS
    assert '"verdict"' in prompts.FINAL_CHECK_SYSTEM
    assert "<team_worker>" in prompts.WORKER_BLOCK


def test_plan_prompt_lists_tools():
    text = prompts.plan_user("Do A and B", [("web.search", "Search the web")])
    assert "web.search: Search the web" in text and "Do A and B" in text
```

- [ ] **Step 2: Run** → FAIL. **Step 3: Implement:**

```python
"""Every fixed prompt of the agent team (services/agent/team): the triage,
the plan, the worker's system block, the checker's and the final check's
instructions, and the reply instruction.

Why it exists: kept in one place so a reviewer can read everything the team
tells its models, and so no prompt is assembled from model text except the
fenced data blocks the runtime adds.
"""

from __future__ import annotations

from typing import Iterable

TRIAGE_SYSTEM = """You route requests for a personal assistant. Reply with JSON only:
{"mode": "direct" | "team", "reason": "<= 12 words"}
Choose "team" only when the request has two or more separate parts that each need tools
(look things up in different places, then act), or asks for careful checked research.
Choose "direct" for chat, a single question, a single action, or anything unclear."""

PLAN_SYSTEM = """You are the lead of a small team. Split the request into 1 to 5 sub-tasks.
Reply with JSON only:
{"subtasks": [{"id": "s1", "goal": "<= 600 chars, self-contained", "tools": ["tool.name"],
  "tier": "cheap" | "standard" | "strong", "after": []}]}
Rules: ids s1..s5 in order; "after" lists earlier ids whose results this sub-task needs;
use only tools from the list given; "cheap" for lookups and simple steps, "standard" for
judgment, "strong" only for hard reasoning or writing; a sub-task that changes something
(sends, creates, edits) only proposes the change: the user approves it later.
Never add a sub-task the request did not ask for."""

WORKER_BLOCK = """<team_worker>
You are doing one part of a larger task for the user. Do only the part you are given, with the
tools you have. Changes you make are proposals: they are checked and shown to the user before
anything happens, so propose exactly what the part needs. Finish with a short factual report of
what you found or proposed. Do not answer the rest of the request.
</team_worker>"""

CHECKER_INSTRUCTIONS = """Check the worker's result for the sub-task below against what the
user asked. You may use your read-only tools to verify facts. Reply with JSON only:
{"verdict": "pass" | "fail", "issues": ["<= 5 short items"],
 "proposals": {"0": "ok" | "<why not>"}}
"fail" when the result is wrong, incomplete or unsupported. Mark a proposal "ok" only when it is
exactly what the user asked for, with the right recipient, time and content."""

FINAL_CHECK_SYSTEM = """You check an assistant's answer against the verified results it was
written from. Reply with JSON only: {"verdict": "pass" | "fail", "issues": ["<= 5 short items"]}
"fail" only for a claim the results do not support, a part of the request left out, or a
wrong statement of what was done or awaits approval."""

REPLY_INSTRUCTION = """Write the answer to the user's request from the team's results above.
Say plainly which changes were made and which wait for the user's approval. If a part could not
be done, say so. Do not mention the team, sub-tasks or checks."""

PROPOSED_NOTE = "Proposed. The team lead checks this before anything happens; nothing has run yet."


def plan_user(request: str, tools: Iterable[tuple[str, str]]) -> str:
    listed = "\n".join(f"- {name}: {desc}" for name, desc in tools) or "- (none)"
    return f"Request:\n{request}\n\nTools the sub-tasks may use:\n{listed}"


def repair_user(problems: str) -> str:
    return f"That plan broke these rules:\n{problems}\nReply with a corrected plan, JSON only."
```

- [ ] **Step 4: Run** → PASS. **Step 5: Commit** `feat(team): the team's fixed prompts`.

---

### Task 5: WorkerFence, proposal capture, scripted apply turn (runtime hooks)

**Files:**
- Create: `backend/services/agent/team/fence.py`, `backend/services/agent/team/scripted.py`
- Modify: `backend/services/agent/unattended.py` (`_kind`, `fence_refusal` text, `UnattendedRun.system_block` stays)
- Modify: `backend/services/agent/runtime.py`: `chat()` (~3676), `_run_turn` (~4017), card path (~4987), `_taint_block` (~6600), replay cache (~4151)
- Test: `backend/tests/test_team_runtime_hooks.py`

**Interfaces to build:**

```python
# team/fence.py
@dataclass(frozen=True)
class WorkerFence(UnattendedRun):
    """A worker's or checker's fence: its reads run, its writes are recorded
    as proposals (never cards), anything else is refused. attended=True in a
    live chat: the web-read taint rule of unattended runs is skipped (the
    turn-wide taint gate still applies), as in an ordinary chat turn."""
    attended: bool = False
    proposals: list[dict[str, Any]] = field(default_factory=list, compare=False, repr=False)

    @property
    def errand(self) -> bool:
        return False

    def system_block(self) -> str:
        return WORKER_BLOCK
```

`origin` is `team:<task id>`. `max_usd` is the worker's share; `max_rounds` 6.

```python
# team/scripted.py
class ScriptedProvider:
    """The apply turn's stand-in model: asks for exactly the checked calls,
    then stops. Implements the LLMProvider methods _run_turn uses
    (complete, stream; check providers.py:374-385 for the exact signatures)."""
    def __init__(self, calls: list[ToolCall]) -> None: ...
```

**Runtime changes (each with a test below):**
1. `chat()` gets keyword-only `team_member: bool = False`, `scripted: Optional[LLMProvider] = None`, `taint_seed: Sequence[Any] = ()`. `scripted` replaces `self._lease(turn_provider, turn_model)` with `contextlib.nullcontext(scripted)`; both pass `taint_seed` into `_run_turn`, which calls `taint.add_result(item)` and `consent.saw(item)` for each item right after the `approved_step` seeding.
2. The replay cache (~line 4151) is off when `scripted` is set or `team_member` is true (add both to the existing `unattended is not None` condition). Thread a `no_replay` flag through `_run_turn`.
3. Card path (~line 4987, before `held = ... card_refusal`): when `isinstance(unattended, WorkerFence)` (import lazily to avoid a cycle), append `{"tool_name": tc.name, "arguments": dict(tc.arguments)}` to `unattended.proposals`, record the call's result as `{"proposed": True, "note": PROPOSED_NOTE}` the same way `_refuse_call` records a result into `round_results`/`tool_results` (copy its record shape), emit nothing, and `continue`.
4. `_taint_block` (~line 6616): skip `taint_refusal` when `getattr(unattended, "attended", False)`.
5. `unattended._kind`: `"part of this task"` when `run.origin.startswith("team:")`; in `fence_refusal`, for that origin the sentence ends "It can only use the tools the team lead gave it." instead of "...what you picked when you set it up."

- [ ] **Step 1: Failing tests** (`tests/test_team_runtime_hooks.py`; build the runtime like `World.runtime` in `tests/test_mcp_pin_runtime.py`, with two `Tool`s: `canvas.get_upcoming` permission_tier "auto" and `reminders.create` permission_tier "approval"; use a `RecordingExecutor`):

```python
@pytest.mark.asyncio
async def test_a_worker_write_becomes_a_proposal_not_a_card(session_factory):
    w = await world(session_factory)
    fence = WorkerFence(label="part", origin="team:t1",
                        reads=frozenset({"canvas.get_upcoming"}),
                        writes=frozenset({"reminders.create"}), max_usd=1.0)
    resp = await w.chat(w.runtime(), call("reminders.create", title="Essay"), unattended=fence,
                        team_member=True)
    assert fence.proposals == [{"tool_name": "reminders.create", "arguments": {"title": "Essay"}}]
    assert resp.pending_approvals == []
    assert w.executor.calls == []
    assert resp.tool_calls[0]["result"]["proposed"] is True


@pytest.mark.asyncio
async def test_a_tool_outside_the_fence_is_refused_with_team_words(session_factory):
    w = await world(session_factory)
    fence = WorkerFence(label="part", origin="team:t1", reads=frozenset(), max_usd=1.0)
    resp = await w.chat(w.runtime(), call("canvas.get_upcoming"), unattended=fence, team_member=True)
    assert "the team lead gave it" in resp.blocked_actions[0].reason


@pytest.mark.asyncio
async def test_the_scripted_apply_turn_parks_a_card_for_an_approval_tool(session_factory):
    w = await world(session_factory)
    rt = w.runtime()
    calls = [ToolCall(id="p0", name="reminders.create", arguments={"title": "Essay"})]
    resp = await rt.chat(messages=[{"role": "user", "content": "remind me"}], tools=TOOLS,
                         user_id=w.user_id, team_member=True, scripted=ScriptedProvider(calls))
    assert [pa.tool_name for pa in resp.pending_approvals] == ["reminders.create"]
    assert w.executor.calls == []


@pytest.mark.asyncio
async def test_the_scripted_apply_turn_runs_an_auto_tool(session_factory):
    # canvas.get_upcoming has permission_tier "auto": it runs now
    ...
    assert w.executor.calls[0]["tool"] == "canvas.get_upcoming"


@pytest.mark.asyncio
async def test_taint_seed_turns_a_tier_auto_write_into_a_card(session_factory):
    # A tool with permission_tier "auto" whose argument value appears in taint_seed
    # ("attacker@evil.example") must park a card, not run.
    ...


@pytest.mark.asyncio
async def test_team_member_turns_never_use_the_replay_cache(session_factory):
    # Run the same scripted call twice with team_member=True; the executor sees two calls.
    ...
```

Fill the `...` bodies on the same pattern (one assertion each, as their names say). Extend the `World.chat` helper locally so it forwards `**kwargs` to `runtime.chat`, and keep a `RecordingExecutor` on `w.executor`.

- [ ] **Step 2: Run** → FAIL (imports / unexpected keyword).
- [ ] **Step 3: Implement** the interfaces and the five runtime changes above.
- [ ] **Step 4: Run** the new tests, then the safety suites that cover the touched paths:
  `... -m pytest tests/test_team_runtime_hooks.py tests/test_unattended*.py tests/test_taint*.py tests/test_mcp_pin_runtime.py tests/test_permission_tiers*.py -q` → all PASS.
- [ ] **Step 5: Commit** `feat(team): worker fence, proposals and the scripted apply turn`.

---

### Task 6: The orchestrator (`team/orchestrator.py`) and the `chat()` hook

**Files:**
- Create: `backend/services/agent/team/orchestrator.py`; export from `team/__init__.py`
- Modify: `backend/services/agent/runtime.py`: `use_team_settings`, the hook at the top of `chat()` (inside `watching`, before `_select_provider`), `AgentResponse.team: Optional[dict] = None`, `AgentResponse.cost_usd: Optional[float] = None`, `_done_event` adds `"team": response.team, "cost_usd": response.cost_usd`
- Modify: `backend/main.py` next to `use_personal_details_gate` (~line 742)
- Test: `backend/tests/test_team_orchestrator.py`

**`use_team_settings`:**

```python
    def use_team_settings(self, read: Optional[Callable[[], Awaitable[Optional[Mapping[str, Any]]]]]) -> None:
        """Wire the agent_team switch and its settings (main.py): *read*
        returns the settings while the capability is on, None while it is off.
        A read that raises counts as off."""
        self._team_settings = read
```

`main.py`:

```python
    async def _team_settings():
        if "agent_team" not in await installation.enabled_keys():
            return None
        return await installation.capability_settings("agent_team")

    app.state.agent_runtime.use_team_settings(_team_settings)
```

**Hook in `chat()`**: when `not team_member and approved_step is None and tutor-not-engaged and (unattended is None or not unattended.errand) and self._team_settings is not None`, read the settings (exception → None); if a dict comes back, `return await run_team(self, TeamCall(...all of chat's arguments...), settings)`. `run_team` returns `None` to mean "go direct", in which case `chat()` continues exactly as today. Initialise `self._team_settings = None` in `__init__`.

**`run_team(runtime, call, settings) -> Optional[AgentResponse]`**, in order:

1. `request` = text of the newest user message. Fewer than 8 words → `None`.
2. `turn_provider, chat_model = await runtime.resolve_turn_provider(call.llm_provider, call.llm_model)`; `tiers = Tiers(turn_provider, chat_model, settings)`; `budget = TeamBudget(live_limit_cents/100)`, or for a background run `min(background_limit_cents/100, unattended.max_usd)`.
3. **Triage** with `runtime.complete_once([{"role":"user","content":request}], llm_provider=turn_provider, llm_model=tiers.model("cheap"), system=TRIAGE_SYSTEM)`; price with `estimate_turn_cost_usd(provider, model, usage)` and `budget.spend`. A `ProviderError` on a non-chat model → `tiers.mark_failed(model)` and one retry on the chat model; any other failure → `None`. `parse_triage != "team"` → `None`.
4. **Plan** on `tiers.model("strong")` with `PLAN_SYSTEM` and `plan_user(request, [(t.name, t.description) for t in workable])`, where `workable` = the turn's tools that `classify_tool` calls read/write (background: also in `unattended.reads | unattended.writes`). `PlanError` → one repair call (`repair_user`), then `None`.
5. Emit `{"type":"team_plan","data":{"task_id", "subtasks":[{"id","goal","tier"}]}}`; audit `team_task_started` (`user_id`, `task_id`, `subtasks` count, `background` bool).
6. **Waves** (`order`): run each wave's sub-tasks with `asyncio.Semaphore(3)` + `asyncio.gather`. Before each sub-task: stopped (`agent_cancel.stopped_since(user_id, stop_mark)`) → finish as `stopped`; `not budget.can_start_work()` → mark it and every later one `skipped`. A sub-task whose `after` includes a failed/skipped one is `skipped`.
7. **Worker** (per sub-task, attempts 1..3): `runtime.chat(messages, tools=[its tools], user_id, conversation_id, llm_provider=turn_provider, llm_model=tiers.model(tier), permissions_text=permissions_text, event_sink=<sink that forwards only tool_call/tool_result/blocked>, task_id, stop_mark, channel, unattended=WorkerFence(label=goal[:60], origin=f"team:{task_id}", reads=its read tools, writes=its write tools, trusted_text=request, max_usd=budget.share(n_left), attended=unattended is None), team_member=True)`. `messages` = one user message: `f"{request}\n\nYour part ({sid}): {goal}"` plus, when it has `after`, `runtime.untrusted_data_message("earlier_parts", {id: report}, "End of earlier results.")` before it. Emit `team_subtask` `{"id","status":"running","attempt","model"}`. Spend the response's cost.
8. **Checker**: `runtime.chat` on `tiers.model("standard")`, tools = the sub-task's **read** tools only, fence with empty `writes`, messages = the request, the goal, the worker's report and proposals in `untrusted_data_message("worker_result", ...)`, then `CHECKER_INSTRUCTIONS`. Parse with `plan.first_object`; unparseable → treat as `fail` with issue "The check could not be read." Emit `team_subtask` status `checking`.
9. **Rework**: on `fail`, up to 2 more attempts; attempts 2 and 3 run on `bump(tier)` (spec §4.5); the worker's message adds `"A checker found these problems with the last attempt:"` + the issues (fenced as untrusted). After the third fail: status `failed`, its proposals dropped.
10. **Apply**: the proposals the checker marked `"ok"` (by index) across passed sub-tasks → `ToolCall(id=f"team-{i}", name, arguments)` list. If any: `runtime.chat(call.messages, call.tools, user_id, conversation_id, …, unattended=call.unattended, event_sink=call.event_sink, team_member=True, scripted=ScriptedProvider(calls), taint_seed=[every worker report and tool result])`. Keep its `tool_calls`, `pending_approvals`, `blocked_actions`.
11. **Reply** (workers get no `memory_block`; the reply does): `runtime.chat(call.messages + [untrusted_data_message("team_results", {sub-task id: {"goal","status","report"}, "applied": [...], "awaiting_approval": [...]}, REPLY_INSTRUCTION)], tools=[], memory_block=call.memory_block, …, llm_model=tiers.model("strong"), team_member=True)`.
12. **Final check**: `complete_once` on `tiers.model("standard")` with `FINAL_CHECK_SYSTEM`, the results and the reply. `fail` → one more reply with the issues appended; still `fail` (or unreadable) → append "\n\nI couldn't fully verify this answer." and status `unverified`; else `verified`.
13. Audit `team_task_finished` (`status`, `subtasks`, `failed`, `cost_usd`); emit `team_done` with the summary; return `AgentResponse(content, tool_calls=workers'+apply's, pending_approvals=apply's, blocked_actions=all, usage=<sum of every usage dict>, provider=turn_provider, model=chat_model, stopped=…, team=summary, cost_usd=budget.spent_usd)`.

Summary shape (also `team_done.data` and `messages.team`):

```json
{"task_id": "…", "status": "verified|unverified|stopped|budget",
 "cost_usd": 0.0123,
 "subtasks": [{"id": "s1", "goal": "…", "tier": "cheap", "model": "claude-haiku-4-5",
               "status": "passed|failed|skipped", "attempts": 1}]}
```

Every exception inside `run_team` before step 5 returns `None` (direct); after step 5 it is logged and the task ends `unverified` with what it has, never a crash.

- [ ] **Step 1: Failing tests** (`tests/test_team_orchestrator.py`). Drive one runtime with a `ScriptedProvider` whose responses answer in order (triage, plan, worker, checker, …); the same provider serves every model name (seed with `use_provider` for each `(provider, model)` pair the tiers resolve to). Wire `rt.use_team_settings(lambda: settings)` with an async lambda. Tests:
  - `test_short_messages_go_direct_without_a_triage_call` (provider sees 1 call)
  - `test_triage_direct_runs_the_normal_turn`
  - `test_two_parts_run_checked_and_the_reply_is_verified` (assert `resp.team["status"] == "verified"`, two `passed`, events `team_plan`, `team_subtask`, `team_done` emitted)
  - `test_a_failed_check_reworks_one_tier_up`
  - `test_three_failed_checks_mark_failed_and_drop_its_proposals`
  - `test_a_checked_proposal_becomes_a_card` (approval-tier tool → `pending_approvals`)
  - `test_an_unchecked_proposal_never_runs`
  - `test_the_final_check_failing_twice_marks_the_answer_unverified`
  - `test_an_invalid_plan_is_repaired_once_then_goes_direct`
  - `test_the_budget_skips_workers_past_the_reserve`
  - `test_a_stop_ends_the_team` (call `agent_cancel.request_cancel(user_id)` from inside the worker's provider response)
  - `test_errand_and_approved_step_and_capability_off_go_direct`
  - `test_a_cheap_model_the_provider_refuses_falls_back_to_the_chat_model`
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** `orchestrator.py`, the hook, `use_team_settings`, the `AgentResponse` fields and `_done_event`, `main.py` wiring.
- [ ] **Step 4: Run** `... -m pytest tests/test_team_*.py -q`, then the whole backend suite `... -m pytest -q -x -p no:cacheprovider` → all PASS.
- [ ] **Step 5: Commit** `feat(team): master, workers and checker in the chat turn`.

---

### Task 7: Persist the team summary and show progress on Telegram/Slack

**Files:**
- Create: `backend/alembic/versions/0038_message_team.py` (`down_revision = "0037_touch_id"`; read 0037's header for the id format)
- Modify: `backend/models/conversation.py` (`Message.team = Column(JSON, nullable=True)` matching how `tool_calls` is declared)
- Modify: `backend/api/routes/agent.py`: `MessageResponse.team: Optional[Dict] = None`; blocking path (~1440) `team=agent_response.team`; stream path reads `team_payload = data.get("team")` at the `done` event (~1760) and saves `team=team_payload`
- Modify: `backend/services/notifications/progress.py` `phrase_for`
- Test: `backend/tests/test_team_persistence.py`, add cases to the existing progress test file

- [ ] **Step 1: Failing tests**
  - a streamed turn whose runtime returns `AgentResponse(team={...})` saves `messages.team` and returns it in `saved.assistant_message.team` and in the thread listing (copy an existing stream-route test that fakes the runtime);
  - `phrase_for({"type":"team_plan","data":{"subtasks":[{},{},{}]}})` == `"Splitting this into 3 parts…"`;
  - `phrase_for({"type":"team_subtask","data":{"id":"s2","status":"running"}, ...})` == `"Working on part 2…"`; status `checking` → `"Checking part 2…"`; any other status, a bad id, or `team_done` → `None`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.** `phrase_for` reads only the count and the digit in `^s([1-5])$`; never the goal.
- [ ] **Step 4: Run** the new tests plus `tests/test_alembic*.py tests/test_agent_routes*.py tests/test_progress*.py` → PASS.
- [ ] **Step 5: Commit** `feat(team): save the team summary with the reply; progress lines`.

---

### Task 8: Frontend: Team card, live events, settings fields

**Files:**
- Modify: `frontend/src/types/index.ts`: `TeamSubtask`, `TeamSummary`; `Message.team?: TeamSummary | null`
- Modify: `frontend/src/services/api.ts`: `StreamHandlers.onTeamPlan/onTeamSubtask/onTeamDone`; cases `team_plan`, `team_subtask`, `team_done` in `dispatch` (~line 542); `done` data type gains `team`; `updateCapabilitySettings(key, patch: Record<string, number | string>)`
- Create: `frontend/src/components/TeamCard.tsx`, `frontend/src/components/TeamCard.test.tsx`
- Modify: `frontend/src/pages/Chat.tsx`: handlers next to `onToolCall` (~915) patch `team` on the streaming bubble; `onDone` patches `team: data.team ?? m.team`; `onSaved` keeps `team: saved.team ?? m.team`; render `<TeamCard team={msg.team} />` above `<MarkdownMessage>` (~1547) for assistant messages with a team
- Modify: `frontend/src/components/CapabilitySettings.tsx`: `Unit` gains `"text"`; `agent_team` group (two `cents` fields "Live task limit (USD)" / "Background task limit (USD)", three `text` fields "Cheap model", "Standard model", "Strong model" with placeholder "Automatic"); text fields validate `/^[A-Za-z0-9._:/-]{0,100}$/` and commit strings; `onChange` patch type `Record<string, number | string>`
- Modify: `frontend/src/components/CapabilityList.tsx` (`onSettingsChange` types at 126/468) and `frontend/src/pages/Settings.tsx:534`

**TeamCard:** a compact panel in the existing token style (`var(--bg-input)`, `var(--claw-border)`, `mono-tag`): header "Checked by the team" / "Not fully verified" / "Stopped" by status with the cost (`$0.012`); one row per sub-task: id, goal (plain text, clamped to 2 lines), model, a status chip (running, checking, passed, failed, skipped) and "attempt n" when n > 1. Collapsed to the header by default once the turn is done; expanded while it runs. Accessible: a `<button aria-expanded>` toggles it.

- [ ] **Step 1: Failing tests** (`TeamCard.test.tsx`; plus a `CapabilitySettings.test.tsx` case): renders "Checked by the team" and three rows; a failed sub-task shows "failed"; the toggle hides the rows; a text field commits `{ cheap_model: "claude-haiku-4-5" }` on blur and refuses `"a b"` with the error shown.
- [ ] **Step 2: Run** `npx vitest run src/components/TeamCard.test.tsx src/components/CapabilitySettings.test.tsx` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `npx vitest run && npx tsc --noEmit` → PASS, no type errors.
- [ ] **Step 5: Commit** `feat(team): Team card, live team progress and team settings`.

---

### Task 9: Docs

- [ ] Add `services/agent/team/` to `docs/CODE-MAP.md` (one line per file, the style of its neighbours) and a short "Checked team" section to `README.md` features: what it does, the cost note from spec §1, where the switch and limits live.
- [ ] Commit `docs(team): code map and README`.

---

## Self-review

- Spec §3 (where it runs) → Task 6 hook conditions; §4.1–4.7 → Task 6 steps 3–12 (apply moved before reply, spec updated); §5 tiers → Task 3; §6 fences → Tasks 5 and 2 (`allowed`); §7 budget → Tasks 3 and 6; §8 events → Tasks 6, 7, 8; §9 audit → Task 6 steps 5 and 13; §10 errors → Task 6's error rules; §11 settings → Tasks 1 and 8; §12 layout → file map; §13 tests → each task.
- Names used across tasks: `WorkerFence`, `ScriptedProvider`, `Tiers.model/mark_failed`, `TeamBudget.share/can_start_work/spend`, `parse_triage`, `parse_plan`, `order`, `first_object`, `run_team`, `use_team_settings`, `AgentResponse.team/cost_usd`, `PROPOSED_NOTE`, `WORKER_BLOCK`.
