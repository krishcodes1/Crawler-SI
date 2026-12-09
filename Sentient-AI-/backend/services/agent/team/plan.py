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
