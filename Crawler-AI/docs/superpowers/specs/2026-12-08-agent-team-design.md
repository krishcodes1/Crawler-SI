# Agent team: design

Date: 2026-12-08. Branch: `feat/agent-team` (from `feat/app-polish` at `6a9ad566`).
Background: the OpenClaw research of 2026-12-07 (`~/CrawlerAI/reports/OpenClaw ideas for Crawler AI.md`).
OpenClaw's own sub-agents are model-driven and its worst autumn 2026 bug (CVE-2026-145077) was a
delegated agent getting more access than its parent. This design keeps the orchestration in code.

## 1. Goal

For a multi-step request, a **master** splits the work into sub-tasks, hands each to a **worker**
on a model tier it chooses, watches them, and has a **checker** verify each result. The reply goes
to the owner, or the background task completes, only when the master and the checker both accept
it. No task is reported done when it is half done.

Cost: a team makes more model calls than one agent (triage, plan, workers, checks, reply). It is
cheaper only because workers run on a cheap tier and see only their own piece, not the whole
conversation. Simple requests therefore skip the team.

## 2. Decisions taken with the owner (2026-12-08)

| Question | Decision |
|---|---|
| When does the team run? | The master decides per request (triage). Simple requests use today's single agent. |
| Where? | Live turns (web, streaming, Telegram, Slack) **and** background runs (scheduled tasks, event triggers, webhooks). Errand runs stay single-agent. |
| Model choice | Three tiers (cheap / standard / strong) from the chat's own provider, set automatically, editable in Settings. |
| Checker rejects | Up to 2 reworks per sub-task, then an honest reply saying what is done and what is not. |
| Checker powers | Reads the worker's report and tool results, and may look again with read-only tools. Never writes. |
| Architecture | Code runs the pipeline; models only make decisions at fixed points (approach A). |
| Low-risk grants | In live turns, a write covered by an existing low-risk grant may run without a card once the checker passes it. Background team runs stay cards-only. |

## 3. Where it runs

`AgentRuntime.chat()` gains one branch at the top, before the single-agent loop, so every caller
gets it: `api/routes/agent.py` (send and stream, which calls `chat`), Telegram, Slack, and
`services/automation/turns.py`.

The team is **never** used for:
- a turn resuming after an approval (`approved_step` set);
- a tutor-mode turn (`tutor` set);
- a turn that is itself part of a team (workers and checkers pass `team_member=True`);
- an errand run (`origin` starting `errand:`): a step-by-step browser flow gains nothing from parts;
- a turn when the capability `agent_team` is off.

A newest message of fewer than 8 words goes direct with no model call. Everything else first asks
triage (§4.1). `direct` runs the existing loop unchanged.

## 4. Flow

### 4.1 Triage
One `complete_once` call on the **cheap** tier, no tools. Input: the newest user message, the
previous two turns (text only, 2,000 characters max), and the names of the tool families offered.
Output JSON: `{"mode": "direct" | "team", "reason": "<= 120 chars"}`. Anything else, or any error,
means `direct`.

### 4.2 Plan
One `complete_once` call on the **strong** tier. Output JSON, validated by `team/plan.py`:

```json
{"subtasks": [
  {"id": "s1", "goal": "<= 600 chars", "tools": ["calendar.list_events"],
   "tier": "cheap", "after": []},
  {"id": "s2", "goal": "...", "tools": ["gmail.search", "gmail.send"],
   "tier": "standard", "after": ["s1"]}
]}
```

Validation (all enforced in code):
- 1 to 5 sub-tasks; ids unique, `^s[1-5]$`;
- every tool is one the turn already offers (for a background run: one the task lists) **and**
  one the background-run fence can classify as a read or a write
  (`services/automation/fence.classify_tool`). That fence never hands out browser, desktop,
  memory, skills, schedule, MCP or tool-finder tools, so a worker never gets them either;
- `tier` is `cheap`, `standard` or `strong`;
- `after` names only earlier ids, so there are no cycles;
- a sub-task with no tools is allowed (pure writing or reasoning).

A request that needs Crawler's browser or desktop in a live chat (form filling, clicking) therefore
cannot be planned and falls back to `direct`, which keeps the step-by-step approvals those flows
need in front of the owner. An invalid plan gets one repair call with the validation errors; a
second invalid plan falls back to `direct`.

### 4.3 Workers
A worker is an ordinary `AgentRuntime.chat()` turn with `team_member=True` and a `WorkerFence`
(§6). Its messages are: a fixed worker system block, the owner's message, its goal, and the
replies of the sub-tasks it waits on (as untrusted data). It does not get the conversation
history or memory beyond what the master puts in the goal.

Scheduling: sub-tasks start when everything in `after` is done; at most **3** run at once.

A worker that calls a write tool does not run it: the call is recorded as a **proposal** (tool,
arguments, the worker's one-line reason) and the worker is told the change is proposed and to
finish. Writes are therefore always a worker's last step.

### 4.4 Check
One checker turn per finished sub-task, on the **standard** tier, `team_member=True`, offered only
the **read** tools among that worker's tools (action category `READ`, the same classification the
unattended fence uses for "a listed read runs").
Input: the goal, the worker's reply, its tool results (untrusted envelope), and its proposals.
Output JSON: `{"verdict": "pass" | "fail", "issues": ["<= 200 chars", ...] (max 5),
"proposals": {"<proposal index>": "ok" | "<why not>"}}`. A proposal is "ok" only when it is what
the goal and the owner's message ask for, with recipients, links and amounts the owner gave.

### 4.5 Rework
A `fail` sends the sub-task back: a fresh worker turn with the same goal plus the checker's
issues and the previous reply. The master moves it one tier up (`cheap → standard → strong`) on
the second attempt. At most **2** reworks per sub-task; after that it is `failed`.
Sub-tasks waiting on a failed one are `skipped`.

### 4.6 Reply and final check
Runs after the writes are applied (§4.7), so the reply can say what ran and what waits for
approval. One `chat()` turn with no tools on the **strong** tier (`team_member=True`, so the
owner's memory, the output scan and the privacy switch apply as in any reply) writes the reply from the passed results only,
and lists in plain words anything failed, skipped, not checked or waiting for approval. The
checker (standard tier, no tools) then checks every claim in the reply against the results:
`{"verdict": "pass" | "fail", "issues": [...]}`. A fail gets one revision; if the revision also
fails, the reply is sent with the line "I couldn't fully verify this answer." and the issues are
audited.

### 4.7 Writes
The proposals the checker marked "ok" go through one **apply turn**: an ordinary `_run_turn` whose
model is a scripted stand-in (`team/scripted.py`) that asks for exactly those calls and then stops.
So every gate of a normal turn applies unchanged (permission check, standing consent, the taint
gate, call checks, the card path, audit rows), with no second implementation:
- **live turn**: standing consent decides as it does today, so a write the low-risk tier or a
  7-day grant covers runs now and its result is in the reply; anything else becomes the usual
  approval card (with its grant offer). The apply turn's messages carry the workers' tool results
  inside an untrusted fence, so the taint gate and the injection tripwire see them;
- **background turn**: the apply turn runs under the task's own `UnattendedRun`, so every write
  becomes a card with the task's TTL, note and origin, as today.

A proposal the checker rejected never becomes a card; the reply says it was not proposed and why.
A write that needs another write's result (create a doc, then share it) is planned as one
sub-task; if its first write needs a card, the reply says so, and after approval the existing
resume path finishes the rest as a normal single-agent turn.

## 5. Model tiers (`team/tiers.py`)

| Tier | Default | Used by |
|---|---|---|
| cheap | the provider's cheap default (below); the chat's model if that is not available | triage, most workers |
| standard | the chat's own model | checker, workers the master marks standard |
| strong | the chat's own model | master (plan, reply), last rework |

Cheap defaults: `gemini → gemini-3.1-flash-lite`, `anthropic → claude-haiku-4-5`,
`openai → gpt-6-luna`, `deepseek → deepseek-flash`, `groq → openai/gpt-oss-120b`. Other providers
use the chat's model. A cheap default (or an owner's override) that the provider refuses is
replaced by the chat's model for the rest of that team task, so a missing model costs one failed
call, never a failed task.

The owner may set each tier's model in Settings ▸ Models ▸ Agent team. Every tier is always
on the **chat's own provider**: a team never sends data to a provider the owner did not pick for
that chat, and an Ollama chat stays on Ollama.

## 6. Fences and permissions

`WorkerFence` reuses `UnattendedRun`'s mechanics (listed tools only, rounds cap, `max_usd`) with
two differences: writes become proposals instead of cards, and in a **live** turn the attended
taint rules apply (the owner is present), while in a **background** turn the existing
`unattended_taint` rules also apply.

**Errand runs.** An errand's browser worker keeps the errand path unchanged: website steps that
commit the owner to nothing run as today (`app_approvals.errand_covers`), steps outside that rule
are refused, and its `browser.checkout` call is the proposal that becomes the errand's one card.
Other workers of the same errand may only search and read (for example, compare prices at other
shops), so the device lock (§4.3) keeps the browser worker alone in the browser.

Invariants, each with a test:
- permissions only narrow: worker tools ⊆ the turn's tools; checker tools ⊆ the reads among the
  worker's tools;
- one level: a `team_member` turn never triages, plans or starts workers;
- no write runs inside a worker or checker turn;
- weekly app approvals never apply inside a team; low-risk grants apply only per §4.7;
- tool results stay untrusted everywhere: in worker inputs, checker inputs and the reply prompt;
  the turn's taint corpus is shared by the whole team task, so a recipient, link or code that
  appeared only in a tool result is flagged on the card as today.

## 7. Budget and stop

One budget per team task:
- live: `TASK_MAX_USD` (0.25 USD) unless the owner sets "Agent team limit per request";
- background: 0.15 USD per run by default ("Team run limit" on the Automations page), counted
  against the existing daily cap.

25 % is reserved for triage, plan, checks and the reply; the rest is split evenly across
sub-tasks as each worker's `max_usd`; a sub-task that finishes under its share returns the rest
to the pool. When the task's spend reaches its limit no new model call starts, running workers
stop at their next step boundary, and the reply is an honest partial one.

The owner's stop (`services/agent/cancel.py`) stops every worker and checker of the task at its
next step boundary, because they all run under the same user's stop mark.

Accounting: budget checks price every call on its own model, exactly. The reply's stored usage is
the sum of all tokens recorded on the master's (strong) model, so `/usage` and the Telegram cost
line show an upper bound for a team turn; the Team card shows the exact total.

## 8. What the owner sees

Events from the orchestrator go through the turn's `event_sink`:
- `team_plan`: sub-tasks with id, goal, tier and model;
- `team_subtask`: id, status (`queued`, `working`, `checking`, `reworking`, `done`, `failed`,
  `skipped`, `not_checked`), attempt, cost so far;
- `team_done`: totals.

Web chat shows a collapsible **Team** card above the reply with one row per sub-task and the
total in the existing cost footer. The final plan and statuses are stored with the assistant
message, so the card survives a reload.

Telegram and Slack: team events become progress lines through the existing paced progress helper
(`services/notifications/progress.py`), in fixed words with numbers only ("Working on part 2 of
3…"), never a model-written goal. Turning those lines into one message edited in place is the
separate guardrail item from the OpenClaw report and applies to team and single-agent turns alike.

## 9. Audit

Every worker and checker turn writes its usual audit rows plus `team_task_id`, `subtask_id`,
`role` (`worker` / `checker` / `master`), `tier`, model and cost. The team task writes
`team_started` (plan) and `team_finished` (statuses, spend, verdicts) rows.

## 10. Errors and fallbacks

| Failure | Behaviour |
|---|---|
| triage error or bad JSON | `direct` |
| plan invalid twice | `direct` |
| worker model error | one retry on the same tier, then `failed` |
| checker error or bad JSON | sub-task `not_checked`; the reply never calls it checked |
| final check error | reply sent with "I couldn't fully verify this answer." |
| budget reached | stop, honest partial reply, `turn_stopped` audit row as today |
| owner stop | everything stops; nothing proposed after the stop becomes a card |
| a card refused by `park_card` (blocked tool, secret guard) | listed in the reply as not proposed |

## 11. Settings

- Capability `agent_team` ("Agent team"), default **on**, risk low (it can never do more than the
  single agent may), in Settings ▸ Permissions.
- Settings ▸ Models ▸ Agent team: cheap, standard and strong model per tier, defaulting to §5.
- Settings ▸ Models: "Agent team limit per request" (default 0.25 USD).
- Automations page: "Team run limit" (default 0.15 USD).

## 12. Code layout

New package `backend/services/agent/team/`, each file with the usual What/Why header:

| File | Purpose |
|---|---|
| `tiers.py` | tier → model for a provider, Settings overrides, live-list check |
| `plan.py` | plan dataclasses, JSON parsing, validation, dependency order |
| `prompts.py` | fixed system prompts for triage, plan, worker, checker, reply, final check |
| `fence.py` | `WorkerFence`, proposals |
| `worker.py` | run one sub-task attempt; returns reply, tool results, proposals, cost |
| `checker.py` | run one check; returns the verdict |
| `orchestrator.py` | `TeamTask`: triage, plan, schedule, device lock, budget pool, reworks, reply, writes, events, audit |

Changes elsewhere: `runtime.py` (the branch at the top of `chat`, `team_member`, proposal
capture at the write gate), a capability module, Settings and Automations fields, the message
row's stored team state (a migration numbered after `0037_touch_id`), the Telegram/Slack progress
message, and the web Team card.

## 13. Testing

A scripted fake provider (pattern of `tests/test_runtime_provider_resolution.py`) answers triage,
plan, worker, checker and reply calls from a script. Tests:
- plan validation: too many sub-tasks, unknown tool, tool outside the turn, cycle, bad tier;
- tiers: cheap default present/absent from the live list, Settings override, Ollama stays local,
  never another provider;
- budget split, pool return, stop at the limit;
- orchestration: happy path; fail then pass after rework with tier bump; two fails → honest
  reply; dependent sub-task skipped; checker error → `not_checked`; final check fail → revision;
- writes: no write runs inside a worker; rejected proposal never becomes a card; passed proposal
  becomes a card; low-risk grant runs only in a live turn; background run is cards-only;
- permissions: worker cannot get a tool the turn lacks; checker gets reads only; a `team_member`
  turn never starts a team;
- device lock: two browser sub-tasks never overlap;
- owner stop cancels every worker;
- events and the stored team state; the web Team card renders statuses; Telegram progress
  message is edited, not resent.

## 14. Out of scope for v1

Workers that start their own teams; agent-to-agent chat; teams in tutor mode; changing provider
inside a team; pausing a team mid-way for an approval and resuming the same team after it.
