"""Parsing the master's triage and plan replies (services/agent/team/plan.py)."""

import json

import pytest

from services.agent.team.plan import PlanError, Subtask, order, parse_plan, parse_triage

OFFERED = ["web.search", "web.read", "canvas.get_upcoming", "reminders.create", "browser.act"]


def allowed(name: str) -> bool:
    return not name.startswith("browser.")


def plan(*subtasks):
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
