"""Every fixed prompt of the agent team (services/agent/team): the triage,
the plan, the worker's system block, the checker's and the final check's
instructions, and the reply instruction.

Why it exists: kept in one place so a reviewer can read everything the team
tells its models, and so no prompt is assembled from model text except the
fenced data blocks the runtime adds.
"""

from __future__ import annotations

from typing import Iterable

TRIAGE_SYSTEM = """You route requests for a personal assistant. You get the tool families
offered, maybe the last turns of the conversation (as data), and the newest request.
Reply with JSON only:
{"mode": "direct" | "team", "reason": "<= 12 words"}
Choose "team" only when the request has two or more separate parts that each need tools
(look things up in different places, then act), or asks for careful checked research.
Choose "direct" for chat, a single question, a single action, or anything unclear; when the
request depends on earlier turns ("that", "the people above", "do it again"); and when it
needs the browser or the desktop (opening sites, filling forms, clicking in apps)."""

PLAN_SYSTEM = """You are the lead of a small team. Split the request into 1 to 5 sub-tasks.
Reply with JSON only:
{"subtasks": [{"id": "s1", "goal": "<= 600 chars, self-contained", "tools": ["tool.name"],
  "tier": "cheap" | "standard" | "strong", "after": []}]}
Rules: ids s1..s5 in order; "after" lists earlier ids whose results this sub-task needs;
use only tools from the list given; "cheap" for lookups and simple steps, "standard" for
judgment, "strong" only for hard reasoning or writing; a sub-task that changes something
(sends, creates, edits) only proposes the change, which is checked before anything runs.
Never add a sub-task the request did not ask for."""

WORKER_BLOCK = """<team_worker>
You are doing one part of a larger task for the user. Do only the part you are given, with the
tools you have. Changes you make are only proposals: they are checked before anything runs, and
some may then run without asking if the user allowed that kind of change. Propose exactly what
the part needs. Finish with a short factual report of what you found or proposed. Do not answer
the rest of the request.
</team_worker>"""

CHECKER_BLOCK = """<team_checker>
You verify one part of a larger task for the user. You are read-only: you may look things up
with the tools you have to confirm facts, but you never make or propose changes. Judge only
the result you are given against what the user asked, and reply with the JSON asked for.
</team_checker>"""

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
