"""The fence of a team worker's or checker's turn (``WorkerFence``): its
listed reads run, its listed writes are recorded as proposals instead of
approval cards, and anything else is refused by the unattended fence it
extends (services/agent/unattended.py).

Why it exists: no write may run inside a worker or checker turn (spec §6).
Recording the call instead lets the worker finish its report; the checked
proposals then run through one scripted apply turn (team/scripted.py),
where every gate of a normal turn decides them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from services.agent.team.prompts import CHECKER_BLOCK, PROPOSED_NOTE, WORKER_BLOCK
from services.agent.unattended import UnattendedRun

# What a worker's write call returns instead of running (fixed words only).
PROPOSED_RESULT: dict[str, Any] = {"proposed": True, "note": PROPOSED_NOTE}


@dataclass(frozen=True)
class WorkerFence(UnattendedRun):
    """A worker's or checker's fence: its reads run, its writes are recorded
    as proposals (never cards), anything else is refused. attended=True in a
    live chat: the web-read taint rule of unattended runs is skipped (the
    turn-wide taint gate still applies), as in an ordinary chat turn.
    ``origin`` is "team:<task id>". ``checker`` gives the read-only
    checker's system block instead of the worker's."""

    attended: bool = False
    checker: bool = False
    proposals: list[dict[str, Any]] = field(default_factory=list, compare=False, repr=False)

    @property
    def errand(self) -> bool:
        # Never the errand path (website steps with no card), whatever the origin.
        return False

    def system_block(self) -> str:
        return CHECKER_BLOCK if self.checker else WORKER_BLOCK

    def propose(self, tool_name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Record a write call as a proposal; returns what the model reads
        as the call's result."""
        self.proposals.append({"tool_name": tool_name, "arguments": dict(arguments)})
        return dict(PROPOSED_RESULT)
