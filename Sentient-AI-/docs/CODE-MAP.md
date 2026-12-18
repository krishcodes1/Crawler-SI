# Crawler AI — Code Map

A new contributor's tour of the repo. Project root is `Sentient-AI-/` (this file's
grandparent dir); the outer git repo just wraps it plus `.github/`. Backend
is FastAPI + SQLAlchemy (async) + Alembic on Postgres; frontend is
React 19 + Vite + TanStack Query + Tailwind v4. The product is internally
"Crawler AI" (formerly SentientAI) — see `README.md` for the pitch.

## How a chat message flows (web)

1. `frontend/src/pages/Chat.tsx` + `frontend/src/components/ChatComposer.tsx` — user types, submits.
2. `frontend/src/services/api.ts` — `sendMessageStream` opens an SSE POST to `/api/agent/conversations/{id}/messages/stream`.
3. `backend/api/routes/agent.py` `stream_message` — auth, loads conversation, calls `_build_tools_and_memory` (capability-gated tool list + rendered memory block).
4. `backend/services/agent/runtime.py` `AgentRuntime.stream_chat` → `_run_turn` — orchestrates the turn.
5. `backend/services/agent/prompt_guard.py` `RuntimePromptGuard.scan_input` — screens user text for injection before anything else runs.
6. `backend/services/agent/providers.py` — the resolved `LLMProvider` (Anthropic/OpenAI-compatible/Ollama) is called for a completion.
7. On a tool call: `backend/services/agent/tool_registry.py` `ConnectorToolExecutor.execute` (or a `services/tools/*` built-in toolkit), gated by `backend/services/agent/permissions.py` and `backend/services/agent/taint.py`.
8. Every intent, tool call and result is appended to the hash-chained log via `backend/services/audit.py` `append_audit_log`.
9. Output is re-scanned (`scan_output`) and redacted if tainted; usage is recorded via `backend/services/usage/summary.py`; `_persist_assistant_detached` in `agent.py` saves the `Message` row and streams the SSE `done` event.
10. `frontend/src/components/MarkdownMessage.tsx` renders the reply; `TokenUsage.tsx` shows the cost line; `ToolScreenshot.tsx` shows a screenshot a tool took, which reaches the live turn once (the `done` event's `images`) and is never saved.

Telegram is a **full chat channel plus approval channel**. Plain text sent to
the bot (`backend/services/notifications/telegram.py`, long-polled from
`getUpdates`) is handed to the `chat` callback built by `agent.py`
`build_chat_applier`, which runs the exact pipeline above (rate limit,
persisted user message, tools + memory, `AgentRuntime.chat`, persisted reply)
inside a per-user conversation titled "Telegram"; screenshots come back via
`sendPhoto`. An Approve/Deny button tap goes to `_handle_callback` → the
`decide` callback from `build_decision_applier` →
`AgentRuntime.approve_action`/`deny_action`, which resumes the parked tool
call through the same executor → audit → and Telegram edits the original
message with the verdict. An approval then runs one more turn
(`_resume_after_approval`), whose history ends on a user-role message
carrying the approved call's whole result in the runtime's tool-result
envelope (`AgentRuntime.approved_call_message`), and its reply goes to the
chat with any card it parked named; when that turn fails or says nothing,
the chat gets what ran and why it stopped, in plain words
(`resume_failure_text`), never a pointer to the web app.

## How a capability switch flows

1. Setup wizard (`frontend/src/pages/Setup.tsx`) or Settings → Permissions (`frontend/src/components/CapabilityList.tsx`) calls `PATCH /api/capabilities`.
2. `backend/api/routes/capabilities.py` `update_capabilities` (admin-only) → `backend/services/installation.py` `InstallationService.set_capabilities` persists the switch and audits it.
3. Each turn, `agent.py` `_capability_view` calls `installation.report()`, which runs every `backend/services/capabilities/*.py` module's `availability()`/`probe()`.
4. `backend/services/agent/tool_registry.py` `build_tools(enabled_capabilities=...)` gates which tools are even offered to the model this turn.
5. `backend/services/capabilities/prompt.py` `render_permissions_block(statuses)` builds the `<permissions>` block `runtime.py` appends to the system prompt, so the model (and the user) knows what's on/off and why.

**Files most likely touched when adding a new tool family** (per
`backend/services/capabilities/README.md`'s "Five steps"):
1. **`backend/services/tools/<family>.py`** — new toolkit (create).
2. **`backend/services/agent/tool_registry.py`** — catalog entry, `_BUILTIN_STANCE`, executor wiring.
3. **`backend/services/capabilities/<key>.py`** — capability declaration (copy `_template.py`), registered in `services/capabilities/__init__.py`.

---

## Entry points & wiring

- `backend/main.py` — FastAPI app: lifespan, `wire_services` (builds installation, telegram manager, runtime, MCP catalog, reminders and page watches onto `app.state`), router mounting, global exception handlers.
- `backend/core/config.py` — `Settings` (pydantic-settings): env vars, provider key fields, placeholder-secret rejection.
- `backend/core/database.py` — async engine/session factory, Alembic-adoption logic for pre-Alembic databases, `backfill_user_llm_defaults`.
- `backend/core/security.py` — password hashing, JWT issue/verify, AES-GCM credential encryption, audit HMAC hashing.
- `backend/core/validation.py` — shared Pydantic validators (`SafeStr`, email/model-id checks).
- `backend/core/http_pinning.py` — connect-time DNS pinning for outbound HTTP (anti-TOCTOU/rebinding).
- `backend/core/network_security.py` — SSRF policy: blocks private/reserved address ranges, per-connector host allowlists.
- `backend/core/logging_config.py` — process-wide `structlog` setup.
- `backend/api/middleware/security.py` — security headers, per-IP rate limiting, request-ID middleware stack.

## API routes (`backend/api/routes/`)

- `_deps.py` — shared deps: `installation_service(request)`, `require_admin`.
- `agent.py` — conversations CRUD, send/stream message, approvals list/decide (`PendingApprovalOut.image` carries a purchase card's screenshot while the checkout is pending; `ApprovalDecisionResponse.images` + `message_id` carry the approved call's own pictures, a checkout's confirmation page, which `_apply_decision` also hands the Telegram applier ahead of the resumed turn's), `POST /agent/stop` (the web Stop button), and the chat/decision appliers the Telegram bot runs; the biggest route file (turn orchestration glue).
- `auth.py` — register/login/refresh, profile & password change, account export/delete, settings.
- `capabilities.py` — capability report + owner-only switch updates + install trigger.
- `connectors.py` — connector CRUD, credential validation, health stats.
- `memory.py` — persistent-memory CRUD.
- `reminders.py` — reminder CRUD.
- `setup.py` — first-run setup: owner account, the one Claude key (two-step check), Mac permission status/requests, Restart Crawler, "Sign in once", completion. The setup chat's prompt and state block live in `services/agent/setup_chat.py`; the screens in `frontend/src/pages/Setup.tsx` and `pages/setup/`.
- `telegram.py` — link-code generation/status/unlink for the approval channel.
- `usage.py` — signed-in account's token/cost usage summary.
- `audit.py` — read-only audit log list/stats/integrity-verify (no write endpoint by design).
- `vault.py` — the owner's payment card (owner-only): `GET /vault/items` (masked views, plus `available` and the `reason` the Settings page shows instead of the form; a 200 always, and it never mints the key), `PUT /vault/card` (loopback peer only; 409 `vault_unavailable` in a container; 422 never echoes the input), `DELETE /vault/items/{id}`. No route returns a number or a blob.

## Agent runtime (`backend/services/agent/`)

- `runtime.py` — `AgentRuntime`: provider leasing, system-prompt assembly, `chat`/`stream_chat`/`_run_turn`, approval resume, image handling; stop checks at step boundaries, the executor's pre-card checks (`precheck_approval`, `approval_arguments`, the async `approval_arguments_async` a `browser.checkout` card is built by, filed under `purchase_rule` when it refuses), a card's picture (`PendingApproval.image`, served through `approval_image` and never stored), the `<purchases>` prompt block sent only when `browser.checkout` is offered (`PURCHASES_SYSTEM_PROMPT`; `SECURITY_SYSTEM_PROMPT` is as before the feature), `_card_risk_note` (no taint heads-up on a checkout card whose merchant is the page's host; plain wording otherwise), `approved_call_message(image_delivered=…)` with `IMAGE_NOT_SHOWN` when no channel forwards a picture, the latest-observation policy for browser and desktop outlines, desktop results audited as facts only, and the browser spend estimate priced per model.
- `cancel.py` — per-user stop requests (the web Stop button, Telegram `/stop`): each piece of work takes a mark when accepted and a stop ends work marked before it; the runtime and the computer toolkit check it. `watching` also counts each user's work in progress: `busy(user_id)` (a heartbeat skips while it is true).
- `providers.py` — `LLMProvider` abstraction: `AnthropicProvider`, `OpenAICompatibleProvider` (OpenAI/Grok/DeepSeek/Groq/Ollama), tool-call/content normalization. `GeminiProvider.search_web` is the provider's own web search (Google Search grounding): it returns only the pages the search cited (site, Google's redirect link, the line each was cited for), never the model's prose; a turn reaches it through `turn_context.TurnModel.search_web` and `web.search` asks it first.
- `prompt_guard.py` — multi-layer prompt-injection scanner: normalization (base64/hex/homoglyph/zero-width), pattern detection, threat levels.
- `taint.py` — CaMeL-lite taint tracking: flags untrusted tool-result content flowing into later tool arguments, escalates auto-approved writes.
- `permissions.py` — `PermissionEngine`: tiers, `ActionCategory`, hard-blocked actions, per-connector policy rows. `("browser", FINANCIAL)` is `USER_CONFIRM` (`FINANCIAL_CONFIRM_KEYS`); every connector's FINANCIAL row stays hard-blocked.
- `tool_registry.py` — connector/tool catalog, capability gating (`_capabilities_of`: the claiming capability plus `_REQUIRED_CAPABILITIES`, so `browser.checkout` needs `purchases` and `browser_control`), `ConnectorToolExecutor` (dispatch to built-in toolkits, connectors, MCP; `FINANCIAL_BUILTINS` names the one financial action ever dispatched, `browser.checkout`; the approval hooks `describe_approval` / `precheck_approval` / `approval_arguments` / `approval_arguments_async` / `approval_image` route `desktop.act`, `browser.act` and `browser.checkout` to their toolkits).
- `approvals.py` — `ApprovalStore` implementations (in-memory + DB-backed `PendingAction` rows), single-use/expiry semantics.
- `approval_chats.py` — no input into Telegram or Slack while any card waits (an Approve tap there is the owner's): the rule `approval_waiting` and its fixed sentence, `chat_site` (telegram.org / slack.com and their subdomains) and the fail-closed `waiting` lookup over the store's `list_pending`; used by the computer toolkit (`rules.chat_app` / `rules.chat_window`), `browser.act` and the `browser.read` click (`test_approval_chats.py`).
- `context_manager.py` — token estimation, per-model context windows, message summarization/compression, offered-tool-set selection, turn-replay cache. The offered array holds up to `MAX_OFFERED_TOOLS` = 64 tools (24 for a model whose window is under 64k tokens, `offered_tool_cap`); a tool is chosen together with its `UNDO_COMPANIONS` (create with list and delete) and its `LADDER_COMPANIONS` (`browser.read` with `browser.act` and `browser.checkout`, the tools its own refusals name), or not at all.
- `audit_facts.py` — `keep_facts`/`FactRules`: what a `tool_executed` audit row keeps of a result by allowlist (numbers, flags, named ids and Crawler's own words; any other list counted). `runtime.result_for_audit` uses it with each skill's rules for `schedule.*`, `study.*` and `triggers.*` results.

## Agent team (`backend/services/agent/team/`)

Spec: `docs/superpowers/specs/2026-12-08-agent-team-design.md`. Entered from `AgentRuntime.chat()`
(`_team_settings_for`) when the `agent_team` capability is on, except for a team member's or apply
turn, a resumed approval, an errand or a tutor-mode turn.

- `orchestrator.py` — `run_team` / `TeamCall`: triage on the cheap tier ("direct" falls back to
  the single agent), a plan on the strong tier, workers in dependency waves (at most three at once)
  as `chat(team_member=True)` turns under a `WorkerFence`, a read-only checker per part with up to
  two reworks one tier up, one scripted apply turn per distinct checked proposal (shared
  `StandingConsent`, taint seeded from everything the task read, `_Task.read`), then the reply and
  its final check. Events `team_plan` / `team_subtask` / `team_done`; audit rows
  `team_task_started`, `team_task_finished`, `team_proposal`, `team_proposal_refused`. Statuses
  verified, unverified, partial, stopped, budget.
- `plan.py` — `parse_triage`, `parse_plan` (1–5 parts, only the turn's own tools, writes classified
  by `fence.classify_tool`), `order` (waves), `first_object`, `PlanError`.
- `tiers.py` — `Tiers`: cheap / standard / strong model on the chat's own provider (`CHEAP_DEFAULTS`,
  owner overrides), `mark_failed` falls back to the chat model, `bump` for reworks.
- `budget.py` — `TeamBudget`: the task's USD pool (live 25¢, background min(15¢, the run's
  limit)), a quarter held back for checking and the reply, even shares for workers.
- `fence.py` — `WorkerFence` (extends `UnattendedRun`): reads run, writes become proposals
  (`PROPOSED_RESULT`), anything else is refused; the checker's variant allows reads only.
- `scripted.py` — `ScriptedProvider`: the apply turn's stand-in model, asking for exactly one
  checked call, so every gate of a normal turn decides it.
- `prompts.py` — every fixed team prompt (triage, plan, worker and checker blocks, final check,
  reply instruction).
- Capability `agent_team` (`services/capabilities/agent_team.py`): limits and tier overrides,
  string settings checked against `installation._MODEL_RE`. Persistence: `messages.team`
  (migration `0038_message_team`). Frontend: `components/TeamCard.tsx`, live state in
  `pages/Chat.tsx`, the `agent_team` group in `CapabilitySettings.tsx`; Telegram/Slack progress
  lines in `services/notifications/progress.phrase_for`.
- Tests: `tests/test_team_*.py`, `TeamCard.test.tsx`.

## Built-in tools (`backend/services/tools/`)

- `desktop.py` — `desktop.screenshot` (mss capture, downscale, capability-gated).
- `web.py` — `web.search`/`web.fetch_page`/`web.research`/`web.screenshot` (screenshot is Playwright-backed; research is one search plus a parallel read of the top sources).
- `html_text.py` — readable-text extraction and search-result parsing helpers used by `web.py`.
- `net.py` — egress guard (SSRF-checked HTTP client) shared by the web tools.
- `reminders.py` — `reminders.now`/`create`/`list`/`cancel` (the model's clock + scheduling).
- `memory.py` — `memory.remember`: saves one fact the user stated about themselves, only through its approval card (refuses secrets, duplicates, memory switched off or full); stores `origin` "agent", or "untrusted" with the card's runtime-set `_read_from`.
- `watch.py` — `watch.create`/`list`/`delete`: the owner's page watches (create and delete behind the approval card; the URL is checked against the network policy).
- `system.py` — capability report tool + `system.install_capability` (fixed argv allowlist installer, e.g. hidden browser).
- `browser/` — Crawler's own browser (one per user, `session.py`; egress guard `guard.py`; sign-in/2FA handoff `handoff.py`; ARIA outline `snapshot.py`). `actions.py` is `browser.read` (READ; its click, which has no card, only follows a plain link to no order path (an order history aside) or clicks a control outside any form on a page with no total, payment method on file or wallet, `markers.read_click_allowed`, and the guard never lets it, or a handoff the model asked for, open an order step or send anything to an order address; while it clicks, no page script sends anything but a GET), `act.py` is `browser.act` (WRITE; a click names a ref or, for what the outline has no ref for, a point `x`, `y` in CSS px of the viewport, the grid of the model's page screenshot, judged by the element there exactly as its ref click would be, a point nothing can be judged at always getting a card, `test_browser_act_point.py`; one card per call unless `bind_async` judged it an errand step on the live page (`_errand`: a key that only moves, typing into search, quantity, zip or promo fields, a site search by GET, a plain link, a click or choice whose English words read as no outcome, cart words for a POST button), stored as `_page.errand` with the target's words and the fields' kinds; tied to the page by `_page` (origin, address and outline, for every act, a key press included); `bind_async` puts a masked picture of the page with the target outlined in red on every card, kept in memory and served by `approval_image`, and a money warning from the page's facts; never into a password or card field, never on `http://`, never a click, submit or Enter that pays — the control that would send the form is judged (`markers.pays`): a purchase-worded button, a form holding a card, a POST to an order path, or a button on a page showing an order total next to a payment method on file is `use_checkout`), `checkout/` is `browser.checkout` (FINANCIAL, one card per purchase: `markers.py` is the one classifier of card fields, buttons that pay and pages where an order is placed, shared by the facts, the outline, the screenshot mask and `browser.act`; `facts.py` reads the origin, the on-screen total nearest the card form, items, card fields and the order button's target off the page, `merchant.py` refuses the wrong or a look-alike host, `amounts.py` parses money, `ledger.py` writes the `purchases` audit rows and sums the last 24 h over every submitted card (a decline excepted), `toolkit.py` runs precheck → begin (the card's facts and an in-memory screenshot) → run (decrypts the card at fill time only, submits, reads the confirmation)). `pagememory.py` is the page the last read observed, which act and checkout are checked against; `egress_proxy.py` is the forward proxy Chrome is launched with (every connection to an address the guard judged; a listed site's walled page is loaded by Chrome through it); `_shared.py` holds the helpers the three toolkits share (the outline, the masked screenshot, the handoff and its window: `hand_over` when a toolkit hands the page to the person, `take_back` on the agent's next action; `settle`, which after the load also waits for the DOM to stop mutating, 250 ms idle within a 2.5 s cap, so the outline's positional refs do not go stale under lazy content (`test_browser_settle.py`); a bot wall, like an HTTP-refused page in `actions.py`, carries `finish_link`, the address the person opens to finish there themselves).
- `computer/` — desktop.observe / desktop.act on this platform's backend (see `docs/superpowers/specs/2026-09-24-computer-control-design.md`). The owner takes over by moving the mouse: an act in the same turn (`cancel.running_mark`) whose pointer (`backend.pointer()`) moved more than `TAKEOVER_SLACK` points from where Crawler's last act left it is refused as `owner_took_over` and the turn is stopped (`test_computer_takeover.py`).
- `computer/my_browser.py` + `services/agent/my_browser.py` — "Use my browser" (capability `my_browser`, macOS, off by default): desktop.act in the owner's own chosen browser (page-only outline, `open_url`, tab address via AppleScript); in an owner's turn ordinary steps run with no card, while sensitive sites (`services/security/sensitive_hosts.py`), one checkout card within the purchase caps, sends, downloads and uploads keep one; never unattended (SECURITY.md "Using your own browser").
- `shortcuts.py` — `shortcuts.list` (READ) / `shortcuts.run` (EXECUTE, a card every run): the owner's Apple Shortcuts through `/usr/bin/shortcuts` (no shell; input and output via temp files; exact names only); capability `shortcuts` ("Run my Shortcuts", macOS only, off by default), never in unattended runs.
- `documents.py` — `documents.find` (READ, claimed by Text autopilot): file names, sizes and dates under ~/Documents, ~/Downloads and ~/Desktop, hidden files and links skipped, never contents; `resolve` is the one check a Gmail `send_email` attachment passes, for its card and again at send (a real file inside one of those real folders, 15 MB at most).
- `site_api.py` — `site_api.discover` (EXECUTE, a card every run): reverse-api-engineer finds the JSON API a site's pages call, headless, scrubbed environment, `--name=value` options, public start URL only; returns its notes and never runs the client (the model reads the endpoints with `web.fetch_page`); capability `site_api` ("Find a site's API", off by default, needs the program installed), never in unattended runs, Blocked sites refused by site rules.
- `service_keys.py` — `service_keys.save_from_clipboard` (WRITE, a card every save, owner only, claimed by "Control this computer", never unattended): "Have Crawler get it" on Security ▸ Service keys opens Chat (`frontend/src/services/chatAsk.ts`), desktop.act copies the key in the owner's Chrome (playbook `runtime.SERVICE_KEYS_SYSTEM_PROMPT`), and this reads it with `/usr/bin/pbpaste`, saves it through `security_keys.store_tested_key` (Settings' Save path) and empties the clipboard; the result names only the last 4 characters, and desktop/browser results hide key shapes (`reputation/keys.hide_service_keys`) before the model sees them.

## Vault and platform secrets

- `backend/services/vault/` — the owner's card, "encrypted in its purse": `keys.py` (`PlatformKeyProvider` = one 32-byte key held only by the OS store, minted by the first `get` — the first card stored — while `check` only reads; `DevFileKeyProvider` for tests and a developer's Linux box, never picked on a Mac or PC; `DisabledKeyProvider` in a container; `select_key_provider`), `crypto.py` (AES-256-GCM `seal`/`open_`, Luhn, brand), `service.py` (`VaultService`: `put_card` validates before touching the key, one card per user, `open_card` only from the checkout toolkit, views are masked). No number, CVC or blob ever reaches a log line, an audit row, an API response or the model.
- `backend/services/platform/` — the only OS branches: `mac.py` (Keychain via `/usr/bin/security -i` with the command, key included, on stdin so the key is never in argv; service "Crawler AI vault"), `windows.py` (DPAPI `CryptProtectData` through a `Crypt32` shim, ciphertext under `<data_dir>/secrets/`), `linux.py` / `container.py` (`SecretStoreUnavailable`); `base.py` adds `get_secret`/`set_secret`/`delete_secret`/`vault_id` to the `Platform` protocol.

## Capabilities (`backend/services/capabilities/`)

- `README.md` — how to add a capability (five steps); read this before touching the registry.
- `__init__.py` — `REGISTRY` of all capabilities, `capability_for_tool`, `default_switches`, `default_context`, probe caching.
- `base.py` — `Capability`, `Availability`, `ProbeResult`, `ReportContext`, `CapabilityStatus` dataclasses.
- `_template.py` — copy-and-fill starting point for a new capability.
- `env.py` — one-shot environment facts (container/platform/executable path) fed into `ReportContext`.
- `installs.py` — the `installs` capability (gates `system.install_capability`).
- `macos.py` — ctypes shims over CoreGraphics for the macOS Screen Recording and Event Posting permissions' preflight/request (Event Posting is computer control's second bucket, beside Accessibility; `test_computer_rules.py`).
- `screen.py` — the `desktop.screenshot` capability (high-risk, off by default, blocked in containers).
- `site_screenshots.py` — the `web.screenshot` capability.
- `telegram.py` — the Telegram capability (a channel, claims no tools).
- `prompt.py` — `render_permissions_block`: turns statuses into the `<permissions>` system-prompt section; the "Buy things for me" line carries the owner's spending limits while buying is on.
- `purchases.py` — the `purchases` capability ("Buy things for me": off by default, high risk, claims `browser.checkout`, native Mac/Windows only because it needs the card vault); `PURCHASE_SETTINGS_DEFAULTS` are the per-purchase ($25) and per-day ($50) caps the owner edits in Permissions.
- `browser_control.py` — the `browser_control` capability (`browser.read`; `browser.act` and `browser.checkout` need it too, through `_REQUIRED_CAPABILITIES`).
- `browser_act.py` — the `browser_act` capability ("Fill in forms and click on sites": off by default, high risk, claims `browser.act`, native Mac/Windows only, `requires=("browser_control",)` so the report shows it blocked while Control a browser is not on).
- `browser_ask_every_step.py` — "Ask before every website step" (off by default, low risk, `tools=()`, `requires=("browser_act",)`): off, a website errand step runs with no card and only outcomes get one; on, every `browser.act` gets its card. Read per call by `AgentRuntime._asks_every_website_step` from the permission adapter's report (unreadable counts as on).
- `reminders.py` — the `reminders` capability.
- `save_memories.py` — the `save_memories` capability (`memory.remember`).
- `page_watch.py` — the `page_watch` capability (`watch.*`; off by default, needs Telegram).
- `web_browsing.py` — the `web_browsing` capability (`web.search`, `web.fetch_page`, `web.research`).

## Installation & settings

- `backend/services/installation.py` — `InstallationService`: owner switches, provider/key resolution (`.env` > DB > default), Telegram token, registration lock, capability report assembly, and a capability's owner-editable numbers (`capability_settings` / `set_capability_settings`, audited as `capability_settings_updated`; `purchase_caps()` is what the checkout toolkit enforces).
- `backend/models/installation.py` — the single-row `Installation` table (`capability_settings` JSON holds only what the owner changed, so a new default reaches every install).
- `backend/api/routes/setup.py` / `capabilities.py` — the HTTP surface over the above (see routes section).

## Connectors (`backend/services/connectors/`)

- `README.md`: the recipe for adding a connector and every rule the registry enforces. Read it first.
- **Adding a connector:** copy `_template.py` to `<key>.py` (header, `ACTIONS`, the class, `DEFINITION`), append `_load("<key>")` to `REGISTRY` in `registry.py`, copy `tests/connectors/_template_test.py` to `tests/connectors/test_<key>.py` without its skip line, then run `tests/test_connector_registry.py` plus the new file. The catalog, credential rules, network allowlist, permission rows and the Connectors page all follow from the definition; no other file changes.
- `definition.py`: the declaration types (`ToolSpec`, `CredentialField`, `OAuthSpec`, `AuthSpec`, `NetworkSpec`, `ConnectorDefinition`).
- `registry.py`: `REGISTRY` (one `_load` line per connector), validated at import; derives the tool catalog, `CREDENTIAL_REQUIREMENTS`, network policies, default permission rows and `GET /api/connectors/types` (`connector_types_payload`).
- `base.py`: `BaseConnector`: rate limiting, error types (`AuthenticationError`, `HardBlockError`, `UserConfirmationRequired`, `RateLimitExceededError`), `path_segment`, the policy-checked and DNS-pinned HTTP helpers `_request` / `_request_json` (one bounded retry, errors with status and vendor code only), `_auth_headers` (secrets) and `_static_headers` (non-secret), `_dispatch`.
- `shaping.py`: output helpers every connector uses (`clamp_limit`, `cap_text`, `collect_pages`, `pick`).
- `factory.py`: builds a live connector from stored (encrypted) credentials, arms its network policy, validates credentials; public names kept for older callers.
- `oauth.py` / `oauth_config.py`: the OAuth broker (PKCE browser sign-in, device code, refresh before expiry, revoke after delete) and the client id / redirect URI resolver (env settings first, then the Google client pair the owner saved on the Apps page: `installation.google_oauth_client`, set via `/api/oauth/google/client`). HTTP surface: `backend/api/routes/oauth.py`; flow rows: `backend/models/oauth_state.py`.
- Connectors: `canvas.py` (Canvas LMS; `canvas_upcoming.py` shapes the rows of `canvas.get_upcoming`, `canvas_assignments.py` those of `canvas.get_assignments` (and one assignment's description as text), `canvas.get_submissions` and `canvas.get_calendar_events`, and `canvas_grades.py` is the grade math of `canvas.grade_whatif`, no I/O), `google_workspace.py` + `google_api/` (Gmail, Calendar, Drive, Docs, Sheets, Contacts), `microsoft.py` + `microsoft_api/` (Outlook mail and calendar, OneDrive, To Do, contacts), `github.py` + `github_api/`, `notion.py` + `notion_api/`, `slack.py` + `slack_api/` + `slack_manifest.json`, `robinhood.py` (read-only crypto; trading hard-blocked). A `<key>_api/` package holds one mixin module per action area when the connector would be too large for one file.
- Slack DM channel (runs on each user's Slack connector tokens): `backend/services/notifications/slack.py` (Socket Mode channel), `slack_manager.py` (one channel per Slack app), `backend/api/routes/slack.py` (link code routes), `backend/models/slack_link.py`, `backend/services/capabilities/slack.py`.
- `backend/models/connector.py`: `ConnectorConfig` (`connector_type` is a plain string validated against the registry), `ConnectorType`/`AuthMethod`/`PermissionTier` enums. Owner setup of the sign-in apps: `docs/connectors-setup.md`.

## MCP (`backend/services/mcp/`)

- `client.py` — minimal JSON-RPC 2.0 over Streamable HTTP MCP client, SSE parsing.
- `integration.py` — wires discovered MCP tools into the tool/permission/audit pipeline; financial-tool-name blocking; name sanitization/namespacing (`mcp.<server>.<tool>`).
- `activity.py` — in-process activity recorder used for connector health stats.

## Notifications (`backend/services/notifications/`)

- `telegram.py` — long-polling `TelegramService` (the getUpdates offset written to `telegram_offset.json` in the app's data folder once each batch is handled, so a restart does not replay it; `test_telegram_offset.py`): link-code linking, `/stop`/`/new`/`/pending`/`/usage`/`/budget`/`/help`, message + callback (approve/deny) handling as per-chat tracked tasks, the per-reply cost line, `NotifyingApprovalStore`.
- `telegram_manager.py` — starts/restarts/stops the poller at runtime as settings change; serializes concurrent apply calls.
- `progress.py` — `TurnProgress`: turns a running turn's tool_call events into short fact-only lines ("Opening canvas.nyit.edu…") and paces them. On Telegram and Slack (given `edit` and `delete`): one message per turn after a 2 s grace, edited in place at most every 1.5 s (newest 8 lines of at most 120 characters, a repeat shown as "×2"), deleted once the reply may go, or edited to "Done." when it cannot be (`test_progress_edits.py`). Elsewhere separate lines (2 s grace, one per 4 s, no repeats, 6 per turn). Either way the reply comes at least 1 s after the last send or edit.
- `reminders.py` — `ReminderService`: delivers due reminders (Telegram when linked).
- `page_watch.py` — `PageWatchService`: the page-watch sweeper (leased claims, guarded fetch, change alerts on Telegram, error backoff).

## Usage / pricing (`backend/services/usage/`)

- `pricing.py` — list-price table and `estimate_cost_usd` per model.
- `summary.py` — aggregates one account's usage across today/7d/30d/all-time windows, per-model breakdown, timezone-aware bucketing.
- `budget.py` — the daily spend cap: today's spend (the `/usage` figure in the person's zone) against `daily_spend_cap`'s limit, and the words of its refusal, 80% line and `/budget`.

## Other services

- `backend/services/audit.py` — `RuntimeAuditLogger` + `append_audit_log`/`append_auth_event`: HMAC hash-chained, per-user tamper-evident log.
- `backend/services/auth.py` — registration, authentication, account lockout tracking.
- `backend/services/memory.py` — renders saved per-user memories into the system prompt (an "untrusted" one prefixed "(from <place>)"); injection screening on write.
- `backend/scripts/verify_audit_log.py` — standalone CLI to verify the audit chain's integrity end to end.
- `backend/scripts/checkout_facts_probe.py` — read-only probe: runs the checkout detector (`collect_checkout_facts` / `classify_facts`) against a live page in Crawler's own browser profile, never submitting anything.

## Models & migrations

Models (`backend/models/`): `user.py` (User, telegram link fields), `conversation.py` (Conversation/Message/MessageRole), `audit.py` (AuditLog/AuditStatus, hash chain columns), `connector.py` (ConnectorConfig + enums), `installation.py` (single-row Installation), `memory.py` (Memory/MemoryCategory/MemorySource/MemoryOrigin), `pending_action.py` (PendingAction — persisted approvals), `reminder.py` (Reminder/ReminderSource/ReminderStatus), `page_watch.py` (PageWatch/PageWatchStatus), `vault_item.py` (VaultItem — the owner's sealed card: kind, label, masked, AES-GCM blob; never plaintext).

Migrations (`backend/alembic/versions/`), oldest first:
- `0001_baseline_schema.py` — baseline schema (everything `create_all()` used to build); stamped, never run, on pre-Alembic DBs.
- `0002_user_is_admin.py` — adds `users.is_admin`, promotes the first account.
- `0003_hot_path_indexes.py` — composite indexes for hot per-user queries.
- `0004_telegram_link.py` — Telegram approval linking columns on `users`.
- `0005_reminders.py` — the `reminders` table.
- `0006_message_usage.py` — per-message token accounting + image attachment metadata.
- `0007_message_model.py` — records which provider/model produced each assistant message.
- `0008_installation.py` — the one-row `installation` table (owner switches, provider, secrets).
- `0009_user_llm_nullable.py` — makes a user's provider/model nullable ("follow the install default").
- `0010_vault_items.py` — the `vault_items` table and `installation.capability_settings` (guarded like 0008/0009).
- `0011_page_watches.py` — the `page_watches` table; revises 0009, beside 0010 and the connectors migrations 0011 to 0014, because databases already ran it there.
- `0015_merge_page_watches.py` — no schema change: joins `0014_slack_channel_links` and `0011_page_watches` into the one head.
- `0017_scheduled_tasks.py` … `0024_media_transcripts.py` — one linear chain on `0016_merge_app_approvals`, one file per top10 skill that adds schema (`backend/alembic/README.md`, "Reserved revisions"); every file is filled, each guarded so an adopted table or column is left alone:
  - `0017_scheduled_tasks.py` — `scheduled_tasks` and `automation_runs` (the unattended ledger), plus `users.timezone`, `conversations.origin` and `pending_actions.origin`.
  - `0018_user_files.py` — `user_files` (encrypted uploads, unique per user and sha256).
  - `0019_tutor_mode.py` — `conversations.tutor_state` and `tutor_locks`.
  - `0020_knowledge_base.py` — `kb_collections`, `kb_documents`, `kb_chunks`, `kb_postings` and `kb_embeddings`.
  - `0021_study.py` — `study_decks`, `study_items`, `study_reviews`, `study_quiz_attempts` and `study_settings`.
  - `0022_event_triggers.py` — `event_triggers` and `trigger_events`.
  - `0023_permission_grants.py` — `permission_grants` and `pending_actions.grant_offer` (and the `low_risk` label of Postgres's `permission_tier` enum).
  - `0024_media_transcripts.py` — `media_transcripts`.

`backend/alembic/env.py` — reads `DATABASE_URL` from `core.config.settings` (no second credential copy); `backend/alembic/README.md` explains the adoption logic for pre-Alembic deployments.

## Backend tests (`backend/tests/`, one theme per file)

`conftest.py` sets dummy env vars, DB session fixtures, auth helpers. Themes:
account export · admin role/tier · agent-loop security · vision/image turns · approval arg re-scanning · approval flow (DB+memory stores, concurrency) · auth-event audit trail · audit event→status mapping · HMAC audit hashing · audit service chaining · audit stats endpoint · auth hardening (XFF, lockout) · capabilities HTTP API · capabilities registry invariants · capability report logic · capability gating at both call sites · concurrency/failure modes · connector behavior (Canvas/Google/Robinhood) · connector route policy · context manager budgets/windows · conversation lifecycle routes · conversation search · desktop screenshot tool · executor security (credentials, scopes) · installation service · MCP integration · MCP client protocol · MCP DNS pinning (rebinding) · persistent memory CRUD · memory search · message usage/attachments · legacy-DB migration adoption · migration schema drift · network policy (SSRF per connector) · Ollama streaming errors · production-hardening config checks · prompt-guard false positives · prompt-guard normalization evasion · prompt-injection red-team suite · provider layer (Anthropic/OpenAI-compatible) · query-efficiency regressions · reminder tools · reminder CRUD/sweeper · resume-after-approval · route-level security · lazy provider resolution · security-middleware ordering · session refresh · Settings/account validation · setup wizard API · SSRF address policy · stream resilience/audit ordering · SSE streaming · built-in system tools (install allowlist) · taint tracking · Telegram approval channel · Telegram decisions answered at once and run off the poll loop (`test_telegram_decisions.py`) · Telegram progress lines (`test_telegram_progress.py`) · Telegram cost line, linked account only and `/stop` (`test_telegram_cost_safety.py`) · the turn resumed after an approved desktop action reaches the chat, or says why it could not (`test_telegram_desktop_resume.py`) · stop requests and the runtime's stop boundaries (`test_agent_cancel.py`, `test_runtime_stop.py`) · desktop acts refused before the card and cards tied to their screen (`test_computer_precheck.py`) · desktop latest-observation policy (`test_desktop_observation_policy.py`) · current provider model families (`test_provider_model_families.py`) · web chat screenshots shown live and never stored (`test_web_chat_images.py`) · Telegram manager lifecycle · tool registry/executor · token usage accounting · per-user LLM follows install default · audit-log verifier CLI · built-in web tools · app wiring (`test_wiring.py`).

Purchases (2026-09-25): the vault (`test_vault_crypto.py`, `test_vault_keys.py`, `test_vault_service.py`, `test_vault_api.py`), the platform secret stores with a recorded `security` argv and a fake DPAPI shim (`test_platform.py`), `browser.act` and the page memory (`test_browser_act.py`), the act switch, the picture on every act card, its money warning and the read-tier click (`test_browser_act_card.py`), the risk note absent on a real-looking host (`test_purchase_card_text.py`), the decision path's confirmation pictures for the web and Telegram (`test_resume_after_approval.py`), the fake site's checkout pages and TLS harness (`test_fakesite_checkout.py`), the checkout parts (`test_checkout_amounts.py`, `test_checkout_merchant.py`, `test_checkout_facts.py`, `test_checkout_ledger.py`) and toolkit (`test_checkout_toolkit.py`), the capability and its caps (`test_purchases_capability.py`), the permission/registry/runtime/Telegram wiring on fakes (`test_purchases_wiring.py`, `test_telegram_purchase_card.py`), and the whole chain through the runtime on the real executor, toolkits, vault, ledger and audit log against the fake shop over TLS (`test_purchase_flow.py`: one card, Approve pays from the vault with the number reaching nothing the model sees, Deny fills nothing, cap / http / wrong or look-alike merchant / changed page / switch off refused). `tests/fixtures/purchase_notice.txt` is the notice the frontend copies.

Top10 wave 0 (`test_integration_seams.py`): the reserved migration chain, `TurnContext`, the one model call (`AgentRuntime._provider_complete`) and the provider-first order in `chat()`, Gemini's `_post_with_retries`, the `default_provider` report fact, the Telegram command/button tables and `/help` text, the Slack keyword handlers, and every `top10:` anchor in its place (removed with the anchors by the cleanup PR).

Top10 wave 1 integration (`test_top10_wave1_integration.py`): where the merged skills meet: `complete_once` honours "Hide personal details from the AI provider" like a chat turn (placeholders out, real values back, the floor either way, a gate error hides), the unattended runner hands the run's conversation's tutor mode to the runtime and keeps a change it made, and "/tutor on" sent with an uploaded file is a normal turn rather than a command; ids every skill writes (UUIDs, commit shas) are never taken for a card or bank account number by the secret detector.

## Frontend pages (`frontend/src/pages/`)

- `Chat.tsx` — main conversation UI: message list, tool/approval cards, streaming.
- `Connectors.tsx` — connector list, create/edit/health.
- `Dashboard.tsx` — home: approvals, connector health, usage snapshot.
- `Login.tsx` — login/register ("Create one" only while registration is open; otherwise a plain hint. A register attempt that gets 403 asks the setup status again and shows the matching hint).
- `Memory.tsx` — memory list/create/edit/search, with a tag saying where each memory's words came from (`origin`).
- `Settings.tsx` — profile, password, Permissions (capabilities), owner Server section, account export/delete.
- `Automations.tsx` — `/automations`: scheduled tasks (create with the reads from `GET /api/schedules/tools`, run now, pause, delete, webhook on/new token/off with the token shown once on its row), reminders and app triggers. The task form also makes a heartbeat (freq `interval`, quiet, hourly by default, overnight windows allowed; its runs a day are shown against `scheduled_tasks`' `runs_per_day` from `GET /capabilities`, with a warning past it) or a webhook-only task (freq `event`), and the `crawler.started` / `task.finished:<id>` hooks.
- `Setup.tsx` — first-run wizard: owner account → provider → Telegram → permissions → summary.
- `AuditLogs.tsx` — audit log browser + integrity verification.
- `Security.tsx` — the Security page shell (`/security`, security wave): loads the viewer once, shows the tabs they may see from `security/tabs.tsx` (`SECURITY_TABS`; owner-only tabs are never mounted for a member) and opens the one named by `?tab=`; see "Security wave" below.
- `approvalCountdown.ts` — shared TTL-countdown hook for approval cards (kept out of Chat's chunk so Dashboard doesn't pull in react-markdown).
- `approvalArguments.ts` — `shownArguments`: the arguments an approval card displays, without the reserved keys a `desktop.act` (`_screen`), `browser.act` (`_page`) or `browser.checkout` (`_checkout`) card stores; `isSentenceCard` (a `browser.act` card is its reason sentence alone, no JSON); `purchaseCard` reads a checkout card's facts and `approvalImage` accepts only a base64 image data URL (shared by Chat and Dashboard).
- `purchaseNotice.ts` — `PURCHASE_NOTICE`, the frontend's copy of the backend's notice ("Crawler can make mistakes…"); a vitest holds it equal to `backend/tests/fixtures/purchase_notice.txt`.

## Frontend components (`frontend/src/components/`)

- `Brand.tsx` — logo/wordmark variants.
- `CapabilityList.tsx` — renders capability switches (on/blocked-with-fix/blocked-until-installed/off) for Setup and Settings; with an `onSettingsChange` handler (Settings only) it renders `CapabilitySettings` under a switch.
- `CapabilitySettings.tsx` — the settings under a switch, saved on blur or Enter through `PUT /capabilities/{key}/settings` within the server's bounds (whole numbers 1 to 10,000): `purchases`' "Per purchase (USD)" / "Per day (USD)", `scheduled_tasks`' per-run and per-24-hours budgets (entered in dollars, stored in cents), runs per 24 hours and background model, `video_transcripts`' minutes per request and per day and days kept, `knowledge_base`'s per-person limits, `agent_team`'s limits and model names, and `model_failover`'s backup provider and model (text fields).
- `ChatComposer.tsx` — message input: text, image attach/paste/drag.
- `ConfirmDialog.tsx` — branded async `window.confirm()` replacement, focus-trapped.
- `ErrorBoundary.tsx` — top-level React error boundary.
- `FormFeedback.tsx` — `ErrorAlert`/`ResultLine` shared form feedback.
- `MarkdownMessage.tsx` — exfiltration-safe markdown renderer for assistant output (untrusted content can't inject live links/images unchecked).
- `PaymentCardSettings.tsx` — Settings ▸ "Payment card" (owner only): the masked stored card with Delete, or the `autoComplete="off"` entry form; posts once, clears the inputs, never renders a stored number; the reason a container gives (`GET /vault/items` `available: false`, or a 409 on save) replaces the form.
- `ProviderErrorText.tsx` — turns an API "fix pointer" into a Settings/Setup link.
- `ProviderForm.tsx` — shared provider-choice form (Setup wizard + Settings ▸ Server).
- `PurchaseApproval.tsx` — the `browser.checkout` approval card (Chat's `ApprovalCard`, Dashboard's `ApprovalRow`): the screenshot, Pay / To / With facts, item lines, the model's note and the notice above Approve/Deny.
- `ServerSettings.tsx` — owner-only Server section (provider, registration toggle).
- `ThemeToggle.tsx` — light/system/dark switch.
- `TokenUsage.tsx` — per-message token/cache caption.
- `ToolScreenshot.tsx` — a tool's screenshot under its tool call, or a note: "Screenshot not kept" after a reload, "not shown" past the 3-per-reply limit.
- `UsagePanel.tsx` — usage-by-window summary panel.
- `formStyles.ts` — shared Tailwind class/style constants for Setup + ProviderForm.
- `toolScreenshots.ts` — which image URLs the chat may show (base64 PNG/JPEG/WebP data URLs only), screenshot alt text, the saved placeholder, which note stands in for a missing screenshot.
- `usageFormat.ts` — token/cost formatting + `Intl.NumberFormat` (fixed locale).
- `layout/Layout.tsx` — app shell: sidebar + outlet, mobile drawer.
- `layout/Sidebar.tsx` — nav links.
- `SecurityNotes.tsx` — the security notes an approval card carries (`PendingApproval.security_notes`), one row per note coloured by severity, as plain text; shown by Chat's `ApprovalCard` and Dashboard's `ApprovalRow` above the risk warning.

## Frontend hooks

- `useFocusTrap.ts` — traps Tab focus inside a modal/drawer.
- `useMediaQuery.ts` — `useSyncExternalStore`-based media-query hook (drives desktop/mobile layout decisions in JS).
- `useResolvedColors.ts` — resolves CSS custom properties to concrete color strings for recharts (which can't consume `var()`).

## Frontend services / types

- `services/api.ts` — the entire backend client: auth, conversations, streaming SSE parsing, connectors, capabilities, usage, setup; at the end, one `// Security wave (S<n>)` section per security skill.
- `types/index.ts` — shared TypeScript types mirroring backend Pydantic models (User, Conversation, CapabilityStatus, UsageSummary, etc); at the end, one `// Security wave (S<n>)` section per security skill.
- `theme.tsx` — `ThemeProvider`/`useTheme` (light/dark/system), synced with `index.html`'s inline bootstrap script.
- `main.tsx` — app bootstrap: router, QueryClient, ThemeProvider, self-hosted font imports.
- `App.tsx` — route table; pages other than Login are lazy-loaded for bundle size.

## Frontend tests (grouped by theme)

Component tests mirror their component 1:1 (`CapabilityList`, `ChatComposer`, `ConfirmDialog`, `ErrorBoundary`, `MarkdownMessage`, `ProviderErrorText`, `TokenUsage`, `UsagePanel`, `Layout`), plus `toolScreenshots.test.ts`. Page tests: `Dashboard.test.tsx`, `Settings.test.tsx`, `Setup.test.tsx`, `Chat.stop.test.tsx` (the Stop button asks the server and keeps the stream), `Chat.screenshots.test.tsx` (a turn's screenshot shows as an image and survives an approval's refetch; a reloaded thread shows the note), `Login.test.tsx` ("Create one" or the closed-registration hint, and the 403 fallback), `approvalCountdown.test.ts`, `approvalArguments.test.ts`. Service tests: `api.test.ts` (general client), `api.approvals.test.ts`, `api.refresh.test.ts` (401→refresh flow), `api.setup.test.ts`, `api.stop.test.ts`. `theme.test.tsx` (theme persistence/sync), `App.test.tsx` (routing/setup redirect). `test/` holds shared fixtures, not tests: `setup.ts` (jsdom matchMedia polyfill), `http.ts` (fetch/location doubles), `capabilities.ts` and `usage.ts` (realistic fixture bodies).

Purchases (2026-09-25): `CapabilitySettings.test.tsx`, `PaymentCardSettings.test.tsx` (never renders a number, posts once, clears the inputs, keeps the form on 422, shows the container's reason from the list or a 409, names a card once, deletes with confirm), `PurchaseApproval.test.tsx` (plus a Dashboard integration case: the purchase card with Approve/Deny and no JSON block), `Chat.approvalCards.test.tsx` and `Dashboard.actCard.test.tsx` (a `browser.act` card is one sentence; the confirmation picture after Approve), `purchaseNotice.test.ts` (equal to the backend fixture), and purchase cases in `CapabilityList.test.tsx`, `Settings.test.tsx` and `approvalArguments.test.ts`.

## Docker & CI

- `docker/Dockerfile.backend` — multi-stage: `dev` (hot-reload uvicorn) / `prod` (non-root, healthcheck).
- `docker/Dockerfile.frontend` — multi-stage: `dev` (Vite server) / `prod` (static build behind nginx, inlined config, `/api` reverse proxy). Locations with their own body limit, each otherwise proxied like `/api/`: `/api/files` (documents), `/api/security/files/` (a file sent to VirusTotal, 21 MB, unbuffered), `/api/security/scam-check` (up to four screenshots as base64, 28 MB) and the regex location for the two chat message routes `^/api/agent/conversations/[^/]+/messages(/stream)?$` (pasted images, 28 MB).
- `docker/docker-compose.yml` — dev stack: Postgres, backend, frontend, bind-mounted source.
- `docker/docker-compose.prod.yml` — prod stack: built images, Postgres/Redis not published to host, required `POSTGRES_PASSWORD`, `ALLOWED_HOSTS` note.
- `.github/workflows/ci.yml` — 5 jobs: `lint` (ruff+mypy), `frontend` (build/lint/vitest+coverage/npm audit), `backend` (pytest on sqlite, coverage), `backend-postgres` (migrate + pytest against real Postgres), secret scan (gitleaks). Runs on every branch push, not just PRs.
- `.github/dependabot.yml` — weekly bumps for pip, npm, docker, github-actions.

## Docs

- `README.md` — project pitch/setup.
- `SECURITY.md` — security posture/reporting.
- `docs/team-handoff-2026-09-23.md` — handoff notes for the capabilities/setup-wizard work that landed on `feat/full-platform-completion`.
- `docs/superpowers/specs/2026-09-23-capabilities-and-setup-wizard-design.md` — design doc for that work.
- `docs/superpowers/plans/2026-09-23-capabilities-and-setup-wizard.md` — implementation plan for that work.
- `docs/superpowers/specs/2026-09-25-purchases-design.md` — design and the five implementation contracts for `purchases` (the vault, `browser.act`, `browser.checkout`, the wiring, the frontend).
- `docs/testing/headless-mac-full-test.md` — the full live test on the headless test Mac (native install, wizard, Telegram, macOS grants, every agent flow, and section 5.2 for a purchase that stops at the approval card); `docs/testing/computer-control-headless-mac.md` is the low-level computer-control smoke test.
- `backend/alembic/README.md` — migration workflow + pre-Alembic adoption.
- `backend/services/capabilities/README.md` — how to add a capability (five steps, referenced above).

<!-- top10:secret_pii_redaction -->
## Secret and personal-data protection (`backend/services/security/`)

- `secrets.py` — `RULES`, the one format table (keys, tokens, cards, IBAN, SSN/ITIN, stated IDs, contact details), `find()`, `looks_like_credential()`; findings carry labels and offsets, never values.
- `policies.py` — the named policies: MEMORY, AUDIT, LOGS, CHANNEL, TOOL_ARGS, MODEL_FLOOR, MODEL_PERSONAL, INDEX.
- `redact.py` — `contains`, `redact_text`, `redact_obj`, `argument_findings`, the structlog processor and `SecretLogFilter` (fail closed).
- `pseudonyms.py` — the per-turn `PseudonymVault` (`[[EMAIL_1@uni.edu]]`, `[[PHONE_1]]`, ...).
- `egress.py` — `ModelEgress` at `AgentRuntime._provider_complete` (the floor, and placeholders for cloud providers), `current_egress`, `is_local_provider`, `redact_for_model`, `redact_for_embedding`.
- `guard.py` — the per-call secret guard the runtime runs for every tool call and in `approve_action`, and the `sensitive_data_hidden` audit row.
- `channels.py` — Telegram and Slack masking, footer and inbound warning.
- `backend/services/capabilities/hide_personal_details.py` — the owner's "Hide personal details from the AI provider" switch (on by default).

<!-- top10:file_extraction -->
### Documents (file_extraction)

One sandboxed reader for every document source: web-chat uploads, Telegram documents and photos, Slack DM files, Drive/OneDrive files, Gmail/Outlook attachments, Canvas course files, and PDF/Office links opened by `web.fetch_page` / `web.research`. Spec: `docs/superpowers/specs/2026-09-30-file-extraction-design.md`.

- `backend/services/workers.py` — the shared isolated-child runner: `safe_child_env` (PATH, SYSTEMROOT, TEMP/TMP/TMPDIR, LANG, LC_ALL, HOME only), `run_worker` (no shell, deadline, cancel, per-line and total stdout caps, NDJSON `on_line`; a threaded `Popen` runner when the event loop cannot start subprocesses; a cancelled run waits up to `REAP_S` for its killed child before the caller cleans up), `WorkerSlots` / `WorkerBusy`.
- `backend/services/files/` — import-free package: `limits.py` (every cap and the UPLOAD / CONNECTOR / WEB_PAGE / WEB_RESEARCH presets), `detect.py` (type from magic bytes; OLE, HEIC, archives refused; `is_document_type`), `sections.py` (`Section`, `Extraction`, `ExtractionRefused`; NFC, invisible/bidi stripped and counted, 3000/4000 splitting), `sandbox.py` (one fresh `python -I worker/main.py` per file, 2 slots, output caps, partial on deadline, working directories left over for an hour swept; `InProcessSandbox` for tests), `documents.py` (`extract`, `read_document`, `limit_notes`: which pages a PDF past the 300-page cap was read to), `registry.py` (opened documents, `tmp_` ids, 30 min, per user), `store.py` (`UserFileStore`: uploads' sections AES-GCM encrypted in `user_files`, dedupe by sha256, 100 files / 200 MB / 30 an hour, 30-day expiry after last read), `window.py` (shown-length windows, `next_start`), `intake.py` (`FileIntake`, `InboundFile`: switch check, store, `file_uploaded` / `file_upload_refused` audit rows with codes only), `prompting.py` (display and prompt names, `attachment_note`), `messages.py` (user sentences per refusal code), `facts.py` (what audit rows and stored transcripts keep: counts, never text or names), `context.py` (`DocumentContext` bound by the executor around web and connector calls; the switch is read lazily).
- `backend/services/files/worker/` — runs only in the child: `main.py` (limits, sockets disabled, header then bytes on stdin), `limits.py` (RLIMIT_AS / CPU / FSIZE on POSIX, a ctypes Job Object on Windows; **the one deliberate exception to "services/platform holds all OS branches"**: the worker must not import the app), `protocol.py` (NDJSON lines), `parsers/` (`pdf.py` pypdf, `ooxml.py` docx/pptx with zip limits and defusedxml, `xlsx.py` openpyxl read-only data-only, `text.py`, `image.py` Pillow with the 40 MP cap). Imports nothing from core, sqlalchemy, structlog or services.agent.
- `backend/services/tools/files.py` — `FilesToolkit`: `files.read` (sections as a list, windows, `next_start`, `page`), `files.list` (metadata only), `files.forget` (DELETE, a card every time; precheck refuses foreign ids under `files_rule`); owns the sandbox, registry and store the process shares (`app.state.files`, `app.state.file_intake`).
- `backend/services/tools/text_budget.py` — `shown_length` / `clip_as_shown`, moved out of `web.py`.
- `backend/services/capabilities/file_reading.py` — "Read files and documents" (on, low risk): claims the three files.* tools and gates, at call time, web and connector documents, `POST /api/files` and channel intake.
- `backend/services/connectors/documents.py` — `read_connector_document` for Drive, Gmail, OneDrive, Outlook and Canvas (switch first, 20 MB cap, CONNECTOR preset); Canvas adds `list_files` / `get_file_text` (courses.read; InstFS/S3 redirect hosts, GET only, no token).
- `backend/services/notifications/telegram_files.py` — `download_telegram_file` (getFile, strict `file_path`, streamed under a cap; the token-bearing URL is never logged). `telegram.py` gains `media_routes` / `file_caption_routes` and album gathering; `slack.py` admits `file_share` only.
- `backend/api/routes/files.py` — `POST /api/files` (raw streamed body, `X-File-Name`), `GET /api/files`, `GET/DELETE /api/files/{id}`. `agent.py`: `SendMessageRequest.file_ids`, `_history_from_rows` (attachment notes), channel `files=` / `images=`, files.* stored as facts.
- `backend/models/user_file.py` + `alembic/versions/0018_user_files.py` — the `user_files` table.
- `frontend/src/components/ChatComposer.tsx` + `fileChips.ts` — documents uploaded on pick, shown as chips; `Chat.tsx` renders file chips from `Message.attachments`.
- `docker/Dockerfile.frontend` — `location /api/files` with `client_max_body_size 21m` and `proxy_request_buffering off`.

<!-- top10:scheduler_briefing -->
### Scheduled tasks and the daily briefing (top10 `scheduler_briefing`)

- `backend/models/scheduled_task.py` — `scheduled_tasks` (prompt, briefing and nudge tasks) and `automation_runs` (one row per run or skipped occurrence; its unique (task, occurrence) index is the no-double-run guard). Migration `0017_scheduled_tasks` also adds `users.timezone`, `conversations.origin`, `pending_actions.origin`.
- `backend/services/scheduler/` — `recurrence.py` (once/daily/weekdays/weekly/monthly at a local HH:MM, DST rules), `timezones.py` (IANA checks, the `X-Crawler-Timezone` capture), `renderers.py` (nudge renderers features register), `briefing.py` (the briefing's gated, audited reads and its text), `commands.py` (Telegram `/schedules` `/briefing` `/timezone` and the Slack keywords), `audit_facts.py` (what a `schedule.*` audit row keeps: ids, status, schedule and tool names, never a prompt, topic or label).
- `backend/services/agent/unattended.py` — the contract for a turn nobody watches (`UnattendedRun`: reads, card-only writes, budget, rounds, card TTL and note, seeds); `runtime.py` applies it at its per-call anchors, and adds `untrusted_data_message`, `resolve_turn_provider` and `complete_once`.
- `backend/services/automation/` — `fence.py` (which tools an unattended run may be given), `ledger.py` (`automation_runs`, the rolling 24-hour budget), `runner.py` (request/outcome/protocol), `turns.py` (the runner, wired by `api/routes/agent.build_unattended_runner` onto `app.state.unattended_runner`), `delivery.py` (the chat messages), `conversations.py`, `errands.py` (`ErrandService`: background errand runs, origin `errand:<id>`, one purchase card held 12 h, switch `errand_runs`), `errand_commands.py` (Telegram `/errands`).
- `backend/services/errands/` — `calendar.py` (reads the Mac Calendar through osascript and the Google Calendar connector), `finder.py` (the model picks errands out of upcoming events and plans each a few days ahead; switch `calendar_errands`); rows in `models/errand.py` (migrations 0033 to 0035).
- `backend/services/notifications/sweeper.py` — `SweepLoop`, `claim`, `backoff_minutes`, `capability_gate`: the one poll-loop design (page watch runs on it). `schedules.py` — `ScheduleService`, the schedule sweeper (also the `NudgeScheduler`: `upsert_nudge` / `cancel_nudge`).
- `backend/services/tools/schedule.py` — the `schedule.*` toolkit and its card hooks; `backend/services/capabilities/scheduled_tasks.py` — the switch and the shared budgets.
- `backend/api/routes/schedules.py` — `/api/schedules` (list, create, pause/resume, delete, run now, the saved time zone).
- Heartbeats, hooks and webhooks (no new table; they live in a prompt task's `recurrence` and `options`): freq `interval` (every 15-1440 minutes, `recurrence.HEARTBEAT_MINUTES` = 60 by default, inside a daily window from `time` inclusive to `until` exclusive, past midnight when `until` is earlier) and `event` (never on the clock, `next_run_at` = `recurrence.NEVER`). Every schedule-service run (clock, run now, hook, webhook) whose reply is only `runner.QUIET_OK` (`is_quiet_ok`, reasoning before `</think>` ignored) is stored and sent nowhere, though it still counts toward the budget and runs-per-day cap; `options.quiet` makes a heartbeat (its prompt gets `QUIET_RULE`, and its clock run is skipped as `skipped_busy`, not queued, while `cancel.busy` says the owner has a turn in flight). `options.hooks` lists `crawler.started` (fired from the lifespan) and `task.finished:<id>` (fired after another task's run; a hook-fired run never fires hooks); `ScheduleService.fire` / `fire_hooks` run one task off the clock with the event as untrusted seed data, at most once a minute per task and source, opening its `automation_runs` row first (`ledger.start_run(run_id=…)`) so the caller gets its id, and replaying an Idempotency-Key admitted in the last 24 hours (in-process). `backend/api/routes/webhooks.py` — `POST/DELETE /api/schedules/{id}/webhook` (owner: token shown once, sha256 stored in `options.webhook`) and `POST /api/webhooks/{id}` (bearer or `X-Crawler-Token`, constant-time, same 404 for a bad token or unknown task, 400 for a `?token=`, 429 with `Retry-After` after 5 wrong tokens from one client (`bad_token_lockout`, the login `AccountLockout`), 32 KB body cap, 200 with `run_id` = admitted, not finished); `core/logging_config.py` and `docker/Dockerfile.frontend` keep its query string out of access logs. The API listens on 127.0.0.1; the README's "Automations" section sends remote callers through Tailscale or an SSH tunnel. Tests: `backend/tests/test_automations.py`.

<!-- top10:tutor_mode -->

## Tutor mode (`backend/services/tutor/`)
- `state.py` — `TutorState` (the `conversations.tutor_state` JSON: the person's switch and the engaged course lock; malformed reads as off), `TutorTurn` (effective state, the block, `allows`, lock engagement from the message or a call's arguments, `tutor.start`, audit events, the notice) and `merge_for_persist` (sticky lock, newest switch wins; no FOR UPDATE).
- `locks.py` — `CourseLock` matching (codes across separators on word boundaries, names, aliases, Canvas `course_id`, `/courses/<id>/` URLs; never tool results), create-time validation (`validate_lock`) and the label sanitiser.
- `prompt.py` — the three fixed `<tutor_mode>` blocks and the reply notices; `policy.py` — the withheld tools and `graded_work_page`; `commands.py` — the `/tutor` grammar and fixed replies per channel.
- `service.py` — `load_tutor_turn`, `persist_tutor_state`, `apply_command`, the owner's lock CRUD with audit rows, the approval guard and the export; `hooks.py` — the runtime call-outs (block, per-call gate, graded-page refusal, round swap, notice).
- Wiring: `api/routes/agent.py` (`TurnContext.tutor`, the `/tutor` intercept in `send_message`/`stream_message`, GET/PUT `/conversations/{id}/tutor`, `build_tutor_applier`, the `_decide_and_record` guard), `api/routes/tutor.py` (owner-only lock routes and the Canvas course picker), `services/notifications/telegram.py` and `slack.py` (`.tutor`), `models/tutor_lock.py`, migration `0019_tutor_mode`, capability `services/capabilities/tutor_mode.py`, and `frontend/src/components/TutorLocks.tsx` (Settings ▸ Permissions, owner only).
- Tests: `backend/tests/test_tutor_*.py`, `frontend/src/components/TutorLocks.test.tsx`.

<!-- top10:knowledge_base -->
### Knowledge base (top10 `knowledge_base`)

- `backend/models/knowledge.py` — `kb_collections`, `kb_documents`, `kb_chunks` (passages with locators; `withheld` for PromptGuard-flagged ones), `kb_postings` (the BM25 inverted index), `kb_embeddings` (float32 vectors). Migration `0020_knowledge_base`.
- `backend/services/knowledge/` — `limits.py` (settings and caps), `text.py` (tokenizer), `chunking.py` (passages and locators), `ranking.py` (BM25, RRF, per-document cap), `vectors.py` (packing, scoring, cache), `screen.py` (redaction and withholding), `sources.py` (URL fetch through the egress guard, connector results, uploads, notes), `store.py` (`KnowledgeService`, every query scoped to the user), `embeddings.py` (backend rule, `EmbeddingSource`), `embedder.py` (`KnowledgeEmbedService` on `SweepLoop`), `facts.py` (audit summaries), `export.py` (account export), `channels.py` (Telegram `/kb`).
- `backend/services/tools/knowledge.py` — the `knowledge.*` toolkit and its card hooks (`precheck`, `bind` with the reserved `_knowledge` key, `describe`); the executor wires it (`ConnectorToolExecutor._knowledge_builtin`), main.py adds the settings and the embedding source.
- `backend/services/capabilities/knowledge_base.py`, `knowledge_semantic.py` — the two switches; `ReportContext.embedding_backend` feeds the second.
- `backend/services/agent/providers.py` — `LLMProvider.embed` / `supports_embeddings` (Gemini, OpenAI, Ollama).

<!-- top10:flashcards_quizzes -->
### Flashcards and practice quizzes (top10 `flashcards_quizzes`)

- `backend/models/study.py` + `alembic/versions/0021_study.py` — `study_decks`, `study_items` (each item's SM-2 state; unique per-deck fingerprint), `study_reviews`, `study_quiz_attempts`, `study_settings` (review limits and the nudge's `scheduled_tasks` id).
- `backend/services/study/` — `srs.py` (SM-2 and interval previews), `items.py` (validation and screening: invisible characters, NUL, PromptGuard, key/card/ID formats, the 3500-character render rule, fingerprints), `render.py` (`Screen`/`Button`, `channel_safe` defanging), `engine.py` (`StudyEngine`: decks, the due queue, conditional-UPDATE grading, quizzes, progress, settings), `channel.py` (`StudyChannel`: the model-free Telegram/Slack flow and its 30-minute cursors), `telegram.py` and `slack.py` (their registration in the channels' dispatch tables; `send_document`), `export.py` (Anki TSV, CSV injection guard, `ExportTokens`, the `study_export` audit row), `nudges.py` (the `study_due` renderer), `prompt.py` (the `<study>` block), `audit_facts.py` (what a `study.*` audit row keeps: ids, counts, grades and scores, never card text, a deck title or an export link).
- `backend/services/tools/study.py` — `StudyToolkit`: the nine `study.*` actions and the delete card's hooks (`precheck`, `bind` adding `_deck`, `describe`); `STUDY_RULE_POLICY`.
- `backend/services/capabilities/study.py` — "Flashcards and practice quizzes" (off, low risk, claims `study.`).
- `backend/api/routes/study.py` — `GET /api/study/export?t=` (one-time link) and `GET /api/study/decks/{id}/export` (signed in).
- `core/logging_config.py` strips the export link's query from access logs; `docker/Dockerfile.frontend` logs `/api/study/export` without it; `services/security/secrets.py` knows the `cse_` token.

<!-- top10:event_triggers -->
### App-event triggers (top10 `event_triggers`)

- `backend/models/event_trigger.py` — `event_triggers` (the rule, pinned to one connector row, its cursor and run counters) and `trigger_events` (queued items; the unique (trigger, key) index is the dedupe guard). Migration `0022_event_triggers`.
- `backend/services/triggers/` — `sources.py` (the sources, their filters and intervals, the Gmail query, the adapters that poll through `executor.execute` on the slugged tool name, `run_check` with the baseline and the seen ring), `facts.py` (capped facts and every message: notify lines, the stop and limit notices, a run's result with foreign URLs defanged), `commands.py` (Telegram `/triggers` and its `tgp:`/`tgr:` buttons, the Slack keywords), `audit_facts.py` (what a `triggers.*` audit row keeps: ids, status and counts, never a prompt, a filter, an account or what a fire saw).
- `backend/services/tools/triggers.py` — the `triggers.*` toolkit and its card hooks (precheck, the async bind that pins `_account`, the card sentence) and the owner's own pause/resume/delete.
- `backend/services/notifications/event_triggers.py` — `TriggerService`: detect (claims, 45 s checks, back-off, the stop after five failures), act (notify, or one run through `app.state.unattended_runner` with caps and the fallback notice), housekeeping, and `enqueue_page_change` (the page-watch hook).
- `backend/services/connectors/canvas_activity.py` — shaping for `canvas.get_announcements` and `canvas.get_recent_grades`.
- `backend/services/capabilities/event_triggers.py`, `trigger_runs.py` — the two switches; `backend/api/routes/triggers.py` — `/api/triggers` (list, pause/resume, delete).
- Tests: `backend/tests/test_trigger_*.py`, `test_event_triggers_capability.py`, `tests/connectors/test_canvas_activity.py`.
- Crawler buddy (what Crawler is doing, live): `backend/services/activity.py` (in-memory per-user feed: the turn, unattended run and trigger check in progress, the last 50 plain lines; hooked from `runtime.py`, `automation/turns.py`, `event_triggers.py`, `schedules.py`, `imessage/poller.py`, `cancel.py`), `backend/api/routes/activity.py` (`GET /api/activity/now`), `frontend/src/pages/Buddy.tsx` + `components/CrawlerStatus.tsx` (worm, the sidebar chip) + `hooks/useActivity.ts`, `desktop/src-tauri/src/buddy.rs` (the pill and its hover card windows, tray "Show Crawler buddy"). Tests: `test_activity.py`, `Buddy.test.tsx`, `CrawlerStatus.test.tsx`, `acl_tests.rs`.

### Text autopilot (iMessage triggers, `text_autopilot`)

- `backend/services/imessage/chatdb.py` — Messages' `chat.db`, read-only (`file:...?mode=ro`): new incoming one-to-one texts, a chat's last lines, the `attributedBody` decoder, handle normalizing. Needs Full Disk Access.
- `backend/services/imessage/poller.py` — `IMessagePoller` (every 3 s while `text_autopilot` and `event_triggers` are on): queues one `trigger_events` row per text from a listed sender (sender, chat, ROWID; never the text), cursor `{"rowid"}` per trigger (none: starts at the newest), `ACCESS` for the probe.
- `backend/services/imessage/autopilot.py` — the run (origin `errand:autopilot:<trigger>`, errand runner twin, $1, 30 rounds), `claim` (one quiet burst per sender), `uncarded` (what runs with no card while "Book without asking" is on: a click on a free page of `RESERVATION_SITES`, `imessage.reply`), the owner's summary and `autopilot_*` audit rows, and the REST-only `create_trigger` / `set_autopilot` / `recent_runs`.
- `backend/services/tools/imessage.py` — `imessage.reply`: recipient pinned to the run's sender (`_reply`), fixed AppleScript through `create_subprocess_exec` with argv only. `browser.act`'s bind adds `_page.booking` (payment, unread, words) on reservation sites (`markers.PAYMENT_*`).
- Hooks: `runtime.py` (after the errand lookup), `unattended.py` (`AUTOPILOT_ORIGIN_PREFIX`: prompt, card note, card refusal, sites), `event_triggers.py` (`act_now`, claim and run for `imessage.received`). Routes: `POST /api/triggers/imessage`, `PUT /api/triggers/{id}/autopilot`, `GET /api/triggers/{id}/runs`. Migration `0041_trigger_autopilot`. Tests: `backend/tests/test_text_autopilot.py`.
- Email autopilot ("Do what my emails ask"): the same run for the owner's one `email.new` watch (`filters.autopilot`, checked every minute) — `autopilot.watch_email` / `_run_email` / `_verified` (`mail_checks.authenticated_sender`: DKIM/DMARC-aligned sender, no other Reply-To) and the pinned `google_workspace.reply`; `POST /api/triggers/email` (owner: both trigger switches on, idempotent) and `POST /api/triggers/{id}/check` ("Check now", once per 10 s); frontend `components/WatchEmailCard.tsx` on `/connectors` (`?watch=email`). Tests: `backend/tests/test_email_autopilot.py`.

<!-- top10:permission_tiers -->
### Risk grades, the low-risk tier and grants (top10 `permission_tiers`)

- `backend/services/agent/risk.py` — the LOW / MEDIUM / HIGH grade of a connector call (`grade_spec`, `grade_tool`), the escalate-only rule builders connectors use in `ToolSpec.risk_check`, registry validation of the declarations, `LOW_RISK_MAX_PER_TURN`, the "Done without asking" line.
- `backend/services/agent/permission_grants.py` — `PermissionGrant` and its stores (in memory; `permission_grants` table), `GRANT_TTL`, `StandingConsent` (one turn's decisions at the runtime's anchors: tiers, grants, the cap, the tripwire, ref_args, the grant offer), revocation and audit helpers for routes and the OAuth broker.
- `backend/models/permission_grant.py` — `permission_grants`; migration `0023_permission_grants` also adds `pending_actions.grant_offer` and the Postgres `low_risk` label.
- `backend/services/capabilities/low_risk_actions.py` — "Make low-risk changes without asking" (on by default).
- `backend/api/routes/permission_grants.py` — `GET` / `DELETE /api/agent/permission-grants`.
- `backend/services/notifications/grant_commands.py` — Telegram `/grants` (`rvg:`) and Slack `grants` / `revoke grants`; the card button is `apl:` (Telegram) and `crawler_approve_low_risk` (Slack).
- Connector specs declare `risk="low"`, `risk_check`, `ref_args` and `low_risk_note` (`services/connectors/definition.py`); `GET /api/connectors/types` lists each connector's `low_risk` actions.
- Frontend: `components/LowRiskGrantButton.tsx` (Chat and Dashboard cards), `components/PermissionGrants.tsx` (Settings ▸ Permissions), the tier option on the Connectors page.

<!-- top10:voice_notes -->
### Voice notes (voice_notes)

Telegram voice notes and audio files become text, a silent "🎤 Heard: “…”" echo, and then a normal chat turn. No model-facing tool, no migration, no frontend change.

- `backend/services/tools/transcribe.py` — the limits (20 MB, 10 minutes, 20000 characters, 14 MB inline for a provider), `sniff_audio_type` (Ogg Opus/Vorbis, MP3, WAV, FLAC, M4A, WebM magic bytes; must match the declared family), `local_engine_installed`, the pinned model (`SPEECH_MODEL_REVISION` / `SPEECH_MODEL_SHA256`, `speech_model_dir()`), `VoiceQuota` (10 notes per 10 minutes, 3600 audio seconds a day, in memory), `LocalWhisperEngine` (one worker at a time, three waiting, deadline 60 s + length, killed on cancel, `safe_child_env` + `HF_HUB_OFFLINE=1`) and `ProviderAudioEngine` (one audio block through `AgentRuntime.complete_once` with the fixed speech-to-text instruction; `[no speech]`).
- `backend/services/tools/transcribe_worker.py` — the child process: stdlib, av, numpy and faster_whisper only; forced demuxer, 16 kHz mono, stops past `--max-seconds`; one JSON line on stdout, never the transcript on stderr.
- `backend/services/notifications/voice.py` — `VoiceNoteService`: `precheck` (switches and engine rule, declared size, length, format, quota; fail closed), `transcribe` (sniff, engine, trust: own note = typed text, forwarded notes and audio files PromptGuard-scanned then fenced or withheld), `voice_note_transcribed` / `voice_note_refused` audit rows (facts and the audio's sha256, never the text); `voice_notes_for(app, ...)` keeps one per process on `app.state.voice_notes`.
- `backend/services/agent/shared_content.py` — `fence_untrusted` (`<shared_content_{nonce}>`, nonce and invisible characters neutralised), `untrusted_spans` (an unclosed fence runs to the end), `untrusted_spans_in`, `outside_fences`. The runtime seeds each turn's `TaintTracker` with the spans (`top10:turn_start:voice_notes`).
- `backend/services/agent/providers.py` — `AUDIO_BLOCK`, `has_audio`, `supports_audio`, `_reject_audio` (Anthropic, OpenAI-compatible, Ollama raise instead of dropping audio), Gemini `inlineData` audio, `provider_hears_audio`.
- `backend/services/capabilities/voice_notes.py`, `voice_notes_cloud.py` — the two switches (tools=()); `ReportContext.speech_local_installed` / `default_provider_audio`.
- `backend/services/tools/system.py` — `ALLOWLIST["speech_to_text"]` (native only; binary-only pip of faster-whisper, then the pinned, hash-checked model download).
- `backend/services/notifications/telegram.py` — `media_routes` voice / audio / video_note → `_route_voice_message` / `_run_voice`; `_run_turn_locked` shared by typed and voice turns (passes `attachments=` / `usage_seed=` when the applier takes them). `slack.py` answers audio clips with a text reply. `api/routes/agent.py`: the applier's `attachments` (stored on the user message) and `usage_seed` (folded into the turn's usage, also on a replay-cache hit).
- `docker/Dockerfile.backend` — optional `WITH_SPEECH_TO_TEXT=1` build arg (compose passes it).

<!-- top10:video_transcripts -->
### Video and podcast transcripts (top10 `video_transcripts`)

- `backend/services/tools/video/` — `toolkit.py` (`VideoToolkit`: `video.transcript` and `video.list`, argument checks, source routing, the 16000-character answer with `next_start` and `find`, the 45 s publisher deadline, the YouTube host rule on every hop (a link that redirects to a YouTube video is not followed but read on the provider path), one saved transcript per asked language, a note when only the first part of a long transcript was kept), `sources.py` (link classification, YouTube ids and `t=`, look-alikes, playlists and channels refused, `display_url`, `url_key`, `YOUTUBE_ALLOWED_PATHS`), `captions.py` (VTT/SRT/SBV/TTML/JSON/HTML/text parsers, rolling-caption collapse, passages of 700 characters and 90 s; plain text whose "times" do not run forward, such as chapter:verse numbers, is read as untimed), `podcast.py` (feeds through defusedxml, episode choice, `<podcast:transcript>` preference, the iTunes lookup), `page.py` (HTMLParser discovery of tracks, YouTube embeds, feeds and players), `provider_video.py` (oEmbed preflight, caps, cost estimate, the fixed reader instruction and schema, output validation, the `video_provider_read` audit row), `store.py` (`TranscriptStore`), `facts.py` (what the audit keeps).
- `backend/services/agent/steering.py` — turn steering: `kind_of(reply, facts)` names the correction a reply needs before it may end a turn (a tool call written as text, a click `browser.read` left to `browser.act`, a "permission is off" claim while nothing was refused) and `note_for(kind)` is the fixed text `AgentRuntime._run_turn` sends back to the model; it never runs anything.
- `backend/services/agent/app_approvals.py` — weekly app approvals (`desktop.act` in listed local apps), one-hour site approvals (`browser.act` clicks on one https host) and website errand steps ("Ask before every website step" off): what each may run with no card (`weekly_covers`, `site_covers`, `errand_covers` with the outcome, link and cart word lists and the errand field kinds), the offers a card carries, and the store. `AgentRuntime._errand_run` binds a `browser.act` once, runs it when `errand_covers` holds (audited `approval: "errand"`), else tries the site's hour, else hands the same bind to the card.
- `backend/services/agent/turn_context.py` — `TurnModel` (the turn's provider, model, Gemini video reader, Gemini web search and usage recorder) bound by `AgentRuntime._run_turn` and undone by `chat()`; `UsageMeter` is the turn's spend.
- `backend/services/agent/providers.py` — `GeminiProvider.read_video_url` (canonical watch URLs only, through `_post_with_retries`).
- `backend/services/notifications/transcripts.py` — `TranscriptJanitor` on `SweepLoop` (expiry and the 200-row cap).
- `backend/services/capabilities/video_transcripts.py` — the switch and `VIDEO_SETTINGS_DEFAULTS`; `InstallationService.video_limits()` reads them.
- `backend/models/media_transcript.py` + `alembic/versions/0024_media_transcripts.py` — the `media_transcripts` table (exported with the account).

## Security wave (security10)

Nine security skills on one shared base. The skills' own sections below are pasted at integration; the shared pieces are:

- `backend/services/security/call_checks.py` — the pre-dispatch call checks: one ordered pipeline (tool rules, MCP pins, site rules, outbound, file reputation) run per call in `AgentRuntime._run_turn`, again in `approve_action`, and as the fail-closed backstop in `ConnectorToolExecutor.execute`; `CallFacts`, `Allow`/`Note`/`Escalate`/`Refuse`, `SecurityNote`, `standard_pipeline` (wired in `main.py`). `AgentRuntime.park_card` makes a card outside a turn through the same checks.
- Security notes on cards — `pending_actions.security_notes` (migration `0025_security_service_keys`), `services/notifications/cards.py` (`security_notes_of`, `security_note_lines`, `offers_standing_consent`: a card with a warning never offers "Allow for 7 days" or "Allow low-risk changes"), Telegram and Slack rendering, `frontend/src/components/SecurityNotes.tsx`.
- The owner's service keys — `InstallationService.service_key` and friends (one AES-256-GCM blob, `.env` wins), `backend/services/reputation/keys.py` (`ServiceKeySpec`, `KeyTestResult`, the four key rows and their testers), `backend/api/routes/security_keys.py` (`/api/security/keys`: test before store, never return a key), `ReportContext.service_keys`.
- `backend/services/tools/security_checks.py` — the `security.*` built-in family (`SecurityToolkit`), filled by the scam check and file reputation.
- `ToolSpec.outbound` (`services/connectors/definition.py`) — which arguments of a write leave the machine, declared on every send, post, comment and share.
- `EgressHooks` (`services/tools/browser/guard.py`) — the site-rules and link-reputation hooks every browser toolkit's guard runs on a navigation.
- `backend/tests/security_stubs.py` and `tests/test_security_scaffold.py` — `STUB_MODULES`, `is_stub`, `requires_real`; every WAVE 0 stub module says `SCAFFOLD_STUB = True` until its skill lands.
- Frontend: `pages/Security.tsx` (the shell, `/security?tab=<id>`), `pages/security/tabs.tsx` (`SECURITY_TABS`: id, label, owner-only, render), one tab component per skill under `pages/security/`, and one `// Security wave (S<n>)` section per skill in `services/api.ts` and `types/index.ts` (`services/api.security.test.ts` pins each call to its route).

### Outbound message checks (security S1)

- `backend/services/security/outbound_text.py` — pure: hidden-character cleaning
  (`clean_text`, `clean_safe_subset`, `hidden_count`, `hides_characters_in_address`), link
  finding in Markdown, HTML, CSS, Slack and bare text (`find_links`), data-carrying links
  (`exfil_findings`), `origin_only`.
- `backend/services/security/outbound_recipients.py` — pure: recipient parsing and
  normalisation, `note_address`, the HMAC (`recipient_hmac`, `hmac_key_id`), `OrgView`,
  `classify`, `address_concern`, `validate_organisation_domain`.
- `backend/services/security/outbound_store.py` — `KnownRecipientStore` (the sent-to history),
  `OrganisationDomainStore`, `UserEmails`, `OrgDomains.for_user` (S9's rule B3),
  `export_for_user`.
- `backend/services/security/outbound.py` — `outbound_fields`, `OutboundFloor` (the executor's
  floor and card bind), `OutboundService` (audit row `outbound_cleaned`, recording after a
  send), `OutboundCheck` (slot 4 of the call checks).
- `backend/api/routes/security_outbound.py` — `/api/security/outbound` (counts, own and
  organisation domains, forget, owner add/remove).
- `backend/services/capabilities/outbound_checks.py`, `backend/models/known_recipient.py`,
  `backend/alembic/versions/0026_known_recipients.py`, Gmail `get_draft`
  (`services/connectors/google_api/gmail.py`), `ToolSpec.outbound` declarations.
- `frontend/src/pages/security/OutgoingMessagesTab.tsx` — Security ▸ Outgoing messages.
- Tests: `test_outbound_text.py`, `test_outbound_recipients.py`, `test_known_recipients_store.py`,
  `test_outbound_check.py`, `test_outbound_executor_floor.py`, `test_outbound_runtime.py`,
  `test_security_outbound_routes.py`, `test_outbound_declarations.py`,
  `test_known_recipients_migration.py`, `tests/connectors/test_gmail_get_draft.py`,
  `OutgoingMessagesTab.test.tsx`.

### Scam checks on new email (security S2)

- `backend/services/security/mail_facts.py` — pure: one email's security facts (the provider's
  topmost Authentication-Results, From, Reply-To, links with shown text and real destination,
  attachment names, a capped visible-text excerpt) from Gmail and Graph payloads; the
  `MailSecurityFacts` answer S1 also reads (scaffold A7).
- `backend/services/security/mail_checks.py` — pure: the signal table, weights, group caps, the
  authenticated-sender dampener, the levels, `may_go_quiet` / `pushes_without_review` /
  `combine`, the reason sentences, the URL list for S4 and the display facts a finding keeps.
- `backend/services/connectors/google_api/mail_security.py`,
  `backend/services/connectors/microsoft_api/mail_security.py` — the bodies of the Gmail and
  Outlook READs `list_new_message_ids` (history and delta cursors) and `get_message_security`
  (answers `{"id", "gone": true}` for a deleted message).
- `backend/services/mail_scan/` — `review.py` (the AI review: provider choice, fenced input,
  parsing, line cleaning, `combine`), `messages.py` (every alert and card text, model-free),
  `actions.py` (the Move-to-Spam/Junk card plan, `park_card` wrapper, account export).
- `backend/services/notifications/mail_scan.py` — `MailScanService`: the sweeper (reconcile,
  detect, review and alert, housekeeping) and the methods the routes call
  (`app.state.mail_scan`).
- `backend/api/routes/security_mail.py` — `/api/security/mail/*`: status, alerts, a card for an
  alert, dismiss, pause or resume a mailbox.
- `backend/services/capabilities/mail_scam_scan.py` — the `mail_scam_scan` switch and its two
  settings.
- `backend/models/mail_security.py` / `alembic/versions/0027_mail_security.py` —
  `mail_scan_cursors` and `mail_scam_findings`.
- `frontend/src/pages/security/MailAlertsTab.tsx` — Security ▸ Mail alerts;
  `mailAlertFormat.ts` — its wording (verdict badges, card lines, mailbox states, notes).
- Backend tests: `test_mail_security_facts.py`, `test_mail_security_checks.py`,
  `tests/connectors/test_google_workspace_mail_security.py`,
  `tests/connectors/test_microsoft_mail_security.py`, `test_mail_scan_service.py`,
  `test_mail_scan_review.py`, `test_mail_scan_messages.py`, `test_mail_scan_routes.py`,
  `test_mail_scan_capability.py`, `test_mail_security_migration.py`.

### Scam checks when asked (security S3)

- `backend/services/scam_check/` — the on-demand "is this a scam?" check: `service.py`
  (`ScamCheckService`: switch, quota, local pass, link and file reputation, one tool-less
  `complete_once` review, verdict, audit; `check_for_tool` for `security.check_scam`;
  `scam_check_for` keeps one per process on `app.state.scam_check`), `review.py` (inputs, the
  fenced review prompt, strict reply parsing, the AI-reason filter), `verdict.py` (the fixed
  rules, reasons and advice, `render_plain` / `render_markdown` / `to_json`, audit facts),
  `links.py` (the S4 and S10 adapters, sender look-alike checks), `quota.py` (`ScamQuota`,
  `RecentChecks`), `records.py` (the fenced user row and the verdict row with usage), `web.py`
  (the web chat's `/scam`), `channels.py` (Telegram `message_interceptors` hook and the Slack
  `scam` keyword).
- `backend/services/security/scam_signals.py` — the local half: wording and hidden-character
  signals, link extraction and label/address pairs, punycode display, `clean_ai_reason`. Stdlib
  only, no network, no model.
- `backend/api/routes/security_scam.py` — `POST /api/security/scam-check` and `GET
  /api/security/scam-check/status` (any signed-in user).
- `backend/services/capabilities/scam_check.py` — the `scam_check` switch and its
  `checks_per_day` setting.
- `frontend/src/pages/security/ScamCheckTab.tsx` — Security ▸ Check for scams;
  `scamVerdict.ts` — headlines, labels and the screenshot reader.
- Backend tests: `test_scam_signals.py`, `test_scam_check_review.py`,
  `test_scam_check_verdict.py`, `test_scam_check_service.py`, `test_scam_check_web.py`,
  `test_scam_check_tool.py`, `test_scam_check_telegram.py`, `test_scam_check_slack.py`.

### Link reputation (security S4)

- `backend/services/security/link_checks.py` — free link checks with no network (look-alike
  letters, brand typos and homographs, bare IPs in every browser spelling, credentials before an
  "@", shorteners, abused endings, script links, link text naming another site), links read the
  way a browser reads them, `lookup_url` (the one rule for what may be sent to Google),
  `display_url`, the card notes (`security_notes`, `coverage_note`, `model_safe_text`), and the
  `LinkChecker` protocol S1, S2 and S3 take (`LocalOnlyLinkChecker` is the null object).
- `backend/services/security/lookalike.py` — look-alike host facts shared by checkout, mail,
  outgoing-message and link checks: confusables, `decode_host` (IDNA 2003, checkout's refusal),
  `browser_host` / `ascii_host` (the host a browser opens, UTS 46), `fold_host` (the UTS 46
  mapping, per code point), `strip_ignored`,
  `registrable_domain`, `lookalike_of`, `mixed_script_reading`, `is_ip_literal`,
  `WELL_KNOWN_BRANDS`, `CONSUMER_MAIL_DOMAINS`.
- `backend/services/reputation/links.py` — `LinkReputation` (`app.state.link_reputation`): the
  owner-keyed Google Safe Browsing / Web Risk lookups, the in-memory verdict cache, the owner's
  limits (mail held to half), cool-downs, single-flight, the browser guard's
  `navigation_check` (`EgressHooks.reputation`), `status()`, `test_google_key` (the key routes'
  tester) and `owner_alert` (key rejected).
- `backend/services/capabilities/link_reputation.py` — the `link_reputation` switch and its
  two limits; blocked until a Google key exists.
- `backend/api/routes/link_reputation.py` — `GET /api/security/link-reputation/status` (owner
  only).
- `frontend/src/pages/security/ServiceKeysTab.tsx` — Security ▸ Service keys: every service a
  key can be saved for, Test / Save / Remove, and the link-check line under the Google rows.

### MCP tool pinning (security S5)

- `backend/services/mcp/pinning.py` — canonical tool definitions and their sha256 fingerprints
  (from the raw tools/list entry), hidden-character handling (`strip_hidden`, `count_hidden`, tag
  decoding), review lines and diffs as text parts, persisted exposed names, the pure reconcile plan
  (trust on first use, the server sentinel, new, changed, reverted, kept off, removed, the cap and
  the 180-day prune; a cached listing never writes), the call decision, the refusal sentences, and
  the owner's review helpers (detail, order, approve, keep off, server-URL comparison).
- `backend/services/mcp/pin_store.py` — `McpPinService` (`app.state.mcp_pins`): reads and writes
  `mcp_tool_pins` (one light query per catalog build, conditional updates, one retry on a racing
  insert), audits `mcp_tool_pinned` / `mcp_tool_changed`, tells the owner's linked chats (fact-only,
  once per pending hash, at most every 6 h per server), `check_call`; route helpers
  (`list_reviews`, `get_owned_pin`, `approve_pin`, `keep_pin_off`), `pin_note_after_owner_test`
  and `reset_pins_if_server_moved` for the connectors routes.
- `backend/services/mcp/pin_check.py` — `McpPinCallCheck`, the `mcp_pin` entry of the pre-dispatch
  call checks. `backend/services/mcp/pin_notify.py` — the channel message, the throttle, the Test
  note and the `mcp_hidden_text` card note.
- `backend/services/mcp/integration.py` — the catalog and dispatcher reconcile every discovery with
  the pins while `mcp_pinning` is on; `sanitize_tool_info` strips hidden characters in every mode;
  `forget_mcp_catalog_cache`.
- Routes: `backend/api/routes/security_mcp.py` (`/api/security/mcp/*`); model
  `backend/models/mcp_tool_pin.py`; migration `0028_mcp_tool_pins`; capability `mcp_pinning`;
  Security page tab `frontend/src/pages/security/McpReviewsTab.tsx` (helpers `mcpReviews.ts`) and
  the Connectors chip `McpReviewBadge.tsx`.

### Breach monitor (security S6)

- `backend/services/breach/` — the breach monitor's building blocks: `addresses.py` (normalise,
  HMAC-digest, seal, open and hint a watched address; pure), `egress.py` (the guarded client's
  resolver for a fixed vendor: policy check on the full URL, SSRF check on the origin only, so no
  log line carries the address), `hibp.py` (HIBP v3 `breachedaccount` and `subscription/status`,
  the process-wide `Pacer`, `parse_breaches`, `check_key` for the Service keys tab),
  `pwned_passwords.py` (the k-anonymity range lookup behind the password-check proxy, its
  per-user limiter), `store.py` (`BreachStore`: every read and write of the two tables, the seen
  list, claims, failures, key holds; `export_for_user`), `messages.py` (model-free alert texts and
  the owner-facing failure sentences).
- `backend/services/notifications/breach_monitor.py` — `BreachMonitorService`: the weekly
  `SweepLoop` sweeper, the owner's Check now, the kick on a "capabilities" change, the audit
  writer (`app.state.breach_monitor`).
- `backend/api/routes/security_breach.py` — `/api/security/breach/*` (owner only) and `POST
  /api/security/pwned-passwords/range` (any signed-in user, gated by the owner's switch).
- `backend/services/capabilities/breach_monitor.py` — the `breach_monitor` policy switch, blocked
  until an HIBP key is configured.
- `backend/models/breach_watch.py` / `alembic/versions/0029_breach_watch.py` —
  `breach_watch_addresses` (sealed address, HMAC digest, schedule, health) and
  `breach_watch_findings` (the seen list).
- `frontend/src/pages/security/BreachMonitorTab.tsx` — Security ▸ Breach monitor (status line,
  watched addresses, breaches, the password check); `pwnedPasswords.ts` — SHA-1 in the browser
  (crypto.subtle or a pure fallback) and the prefix-only check.
- Backend tests: `test_breach_addresses.py`, `test_breach_hibp_client.py`,
  `test_pwned_passwords_client.py`, `test_breach_monitor_service.py`, `test_breach_monitor_api.py`,
  `test_breach_monitor_capability.py`, `test_breach_watch_migration.py`.

### Site rules for the browser (security S7)

- `backend/services/site_rules/` — the owner's site rules for Crawler's browser and web reads (local
  only: no network, no model, no key).
  - `patterns.py` — what a typed site means (`parse_site`, `validate_kind`), how a browser reads a
    host (`host_of`, Chromium's UTS #46 mapping, linear on hostile input), `PatternIndex` (exact,
    then longest `*.` suffix), the keyed `host_hash` for audit rows.
  - `sensitive_sites.py` — the built-in categories (banks, brokers, crypto, government; Always ask by
    default) and `PROTECTED_PATTERNS` (sign-in, CAPTCHA and payment hosts that are never Blocked).
  - `snapshot.py` — `SiteRuleSnapshot`: the immutable view every reader asks (precedence, the
    protected downgrade, the checkout-window exemption), plus the card notes and read notices.
  - `messages.py` — every sentence the owner, the approver or the model reads.
  - `store.py` — rows of `browser_site_rules` (model `models/browser_site_rule.py`, migration 0030):
    create/update/delete/set_category, each audited in the same transaction.
  - `service.py` — `SiteRulesService`: the cached snapshot (refreshed after owner changes, on a
    "capabilities" change and every 60 s), the per-user guard hook, the resolver wrapper, the call
    check, recent hits and the de-duplicated hit audit rows.
  - `hooks.py` — `SiteRuleGuardHook` (`EgressHooks.site_rules`: `Guard._route` and
    `_shared.observe`) and `wrap_resolver` (the web toolkit's hops).
  - `check.py` — `SiteRulesCallCheck`, slot 3 of the call checks.
- `backend/api/routes/security_site_rules.py` — owner-only `/api/security/site-rules` (list, add,
  change, remove, set a category, check a site).
- `backend/services/capabilities/browser_site_rules.py` — the `browser_site_rules` switch.
- `frontend/src/pages/security/SiteRulesTab.tsx`, `siteRulesFormat.ts` — the Security page's "Site
  rules" tab.
- Hook points: `main.wire_services` builds the service, passes `EgressHooks(site_rules=...)` to the
  three browser toolkits, wraps the executor's `WebToolkit` resolver, and registers the call check
  third.
- Tests: `test_site_rules_patterns.py`, `test_site_rules_sensitive_list.py`,
  `test_site_rules_snapshot.py`, `test_site_rules_service.py`, `test_site_rules_call_check.py`,
  `test_site_rules_guard.py`, `test_site_rules_observe.py`, `test_site_rules_web.py`,
  `test_site_rules_routes.py`, `test_site_rules_capability.py`, `test_site_rules_wiring.py`,
  `test_site_rules_browser.py`, `test_site_rules_migration.py` (helper `tests/site_rules_fakes.py`);
  frontend `SiteRulesTab.test.tsx`, `siteRulesFormat.test.ts`.

### Tool rules (security S9)

- `backend/services/security/tool_rules/` — rules on tool-call arguments (security S9): a call
  that breaks one becomes an approval card naming the rule.
  - `grammar.py` — the rule grammar and its validation (name, glob, conditions, the regex safety
    check with its step estimate), summaries, the audit digest, the catalog and the preview's
    matching.
  - `values.py` — leaf selection, text normalisation (NFKC, invisible characters, homoglyph
    folding), address, link and host extraction in linear time, domain matching, numbers.
  - `engine.py` — `evaluate`: the pure evaluator (built-ins B1-B4 first, then owner rules oldest
    first; anything that cannot be checked asks).
  - `builtins.py` — the four built-in rules (address seen only in read content, more than 10
    recipients, sharing outside the organisation, link seen only in read content).
  - `context.py` — what the person wrote versus what Crawler only read, from the turn's messages.
  - `texts.py` — every user-facing sentence: card reasons and notes, the executor's fixed
    refusal, owner notices, validation reasons.
  - `store.py` — `DbToolRuleStore` (rows, audit rows, the 30 s snapshot cache) and
    `InMemoryToolRuleStore`.
  - `check.py` — `ToolRulesCheck`, first in the call-checks pipeline (turn, approve and execute
    stages).
- `backend/api/routes/security_tool_rules.py` — owner-only tool rules (list, add, remove,
  built-in switches, preview, catalog), with the loosening notices.
- `backend/services/capabilities/tool_rules.py` — the `tool_rules` policy switch.
- `backend/models/tool_rule.py` / `alembic/versions/0031_tool_rules.py` — `tool_rules`,
  `tool_rule_builtins`.
- `frontend/src/pages/security/ToolRulesTab.tsx` — Security → Tool rules.
- Backend tests: `test_tool_rules_grammar.py`, `test_tool_rules_engine.py`,
  `test_tool_rules_store.py`, `test_tool_rules_runtime.py`, `test_tool_rules_routes.py`,
  `test_tool_rules_migration.py`, `test_tool_rules_capability.py`.

Under "API routes": `security_tool_rules.py — owner-only tool rules (list, add, remove, built-in
switches, preview, catalog)`. Under "Models & migrations": `tool_rule.py — tool_rules,
tool_rule_builtins (0031)`.

### File reputation (security S10)

- `backend/services/file_reputation/` — VirusTotal hash lookups with the owner's key:
  `virustotal.py` (`VirusTotalClient`: lookup, upload, analysis under the `virustotal_lookup` and
  `virustotal_upload` network policies; `parse_file_report`, `verdict_of`, `test_key` for the
  Service keys tab), `quota.py` (`VirusTotalQuota`: reserve-before-request limits from the request
  log, the 429 cool-down, the rejected-key pause), `store.py` (`FileReputationStore`: every read
  and write of the three tables, `source_ref` encryption, the `source_key` HMAC, claims, purge),
  `holder.py` (`ByteHolder`: bytes an approved upload may send, in memory with a TTL),
  `byte_sink.py` (stdlib: the 25 MB cap, the hash helpers, the contextvar sink the mail hash
  actions hand bytes to), `kinds.py` (risky files by magic bytes, extension and type),
  `verdicts.py` (`FileVerdict` and every sentence; never "safe"), `alerts.py` (alert texts,
  defanged), `service.py` (`FileReputationService`: switch and key, cache, quota, in-flight
  dedupe, rows, alerts, the intake screen and annotate, mail checks, uploads, sweep, status;
  `app.state.file_reputation`), `toolkit.py` (`FileReputationToolkit`: `security.check_file` and
  `security.upload_to_virustotal` with the upload card's precheck, bind and describe),
  `sweeper.py` (`FileReputationSweeper` on `SweepLoop`: queued lookups, analysis polls, purges;
  `kick()` after an upload), `call_check.py` (`FileReputationCallCheck`: a `file_flagged` note on
  forwarding mail with a flagged attachment or saving a flagged upload to the knowledge base).
- `backend/services/connectors/google_api/attachment_hash.py`,
  `backend/services/connectors/microsoft_api/attachment_hash.py` — the bodies of the
  `get_attachment_hash` READs (SHA-256, size, name and type only; 25 MB cap before download).
- `backend/api/routes/security_files.py` — `/api/security/files` (list, check a browser-computed
  fingerprint, request an upload card, forget).
- `backend/services/capabilities/file_reputation.py` — the `file_reputation` switch, blocked until
  a VirusTotal key exists; four owner-editable limits.
- `backend/models/file_reputation.py` / `alembic/versions/0032_file_reputation.py` —
  `file_reputation_verdicts`, `file_reputation_checks`, `file_reputation_calls`.
- `frontend/src/pages/security/FileChecksTab.tsx` — Security ▸ File checks; `fileHash.ts`
  (SHA-256 in the browser), `fileCheckFormat.ts` (labels and tones, never a success colour).
- Intake hooks: `services/files/intake.py` calls `screen` for every inbound file and `annotate`
  for attachment entries; `services/files/prompting.py` appends `attachment_check_line`.
- Backend tests: `backend/tests/file_reputation/` and `backend/tests/connectors/test_attachment_hash.py`.

### Runtime guardrails (2026-12, from the OpenClaw comparison)

- Repeat-call guard (backlog B5): `backend/services/agent/runtime.py` — `repeat_key`, the
  `REPEAT_*` constants and the check at the top of each call in `_run_turn`. The same call (tool name
  as called, so each account counts apart; arguments as sorted-key JSON) a third time in one turn is
  not run and the model reads `REPEAT_NOTE` (`tool_repeat`, audited, in the web's refused list); the
  fifth ends the tool rounds (`tool_repeat_limit`; the rest of its round gets `tool_blocked` rows) and
  the turn closes like the round cap, with a no-tools wrap-up led by `REPEAT_STOP_REPLY`. A counted
  call that ran and that the tool registry files as a write, delete, run or payment (`_reads_only`)
  clears the reads' counts, so checking a write landed is no repeat; writes keep counting, and an
  MCP tool resets nothing. `browser.*` and `desktop.*` neither count nor reset. Tests:
  `test_tool_repeat_runtime.py`.
- Model failover (capability `model_failover`, on, low risk; settings `fallback_provider` and
  `fallback_model`, both blank = off): `backend/services/agent/failover.py` (`provider_trouble`:
  only an unreachable provider (`ProviderError.unreachable`; not a misconfigured base URL), a refused
  key (`key_refused`: HTTP 401-403, or a 400 whose structured error says so, Gemini's
  `API_KEY_INVALID` or Anthropic's credit balance, `providers._key_refused`), HTTP 404, 408, 429 or
  5xx rests a pair or moves a turn; any other 400, a 413/422, a context or output limit, a safety
  block or a blank reply surfaces as before; `backup_pair`: both settings, a different pair, never a cloud provider or an
  Ollama `-cloud`/`:cloud` model for an Ollama turn; `Cooldowns`: a pair rests exactly
  `retry_after` (every provider reads Retry-After on a 429), 600 s after a refused key, else
  60 s, then 300 s on a failure within 300 s once that rest is over (failures during a rest leave
  it as it is); a success clears it, and `invalidate_providers` (a key or default changed) clears
  them all). `runtime.py`: `use_failover_settings` (wired in `main.py`), `_backup_for`, `_builds`,
  `_fail_over` (skips, unrested, a backup that cannot take the turn's pictures or sound); `chat`
  sends a turn whose pair is resting straight to the backup when it can take the turn's pictures
  and sound (that turn has no failover of its own:
  a failing backup does not send it back to the resting primary), and `_run_turn` asks a failed
  model call again on the backup once (lease held on the turn's `AsyncExitStack`), then runs the
  rest of the turn there; a Stop during the backup's call rests nothing. The response names the
  pair that ran last and carries `cost_usd` after a failover: each call at its own pair's list
  price, None once a call's model has none (the turn's meter, which charges such a call at the
  highest listed rates, is for the spend caps only);
  the `sensitive_data_hidden` row names both providers. Team member and apply turns, unattended
  runs (their runner retries on the chat model) and `complete_once` never fail over. Frontend: the
  `model_failover` group in `CapabilitySettings.tsx`. Tests: `test_model_failover.py`,
  `test_providers.py`, `CapabilitySettings.test.tsx`.
- A reply's exact cost: `messages.cost_usd` (migration `0040_message_cost`, null = priced from
  tokens), stored from `AgentResponse.cost_usd` / the done frame's `cost_usd` (a failover, or a
  team: `_Ledger.priced_usd`, None once a call is unpriced, while the team's limit and a background
  run's budget count `team["cost_usd"]`, the high estimate) by the `api/routes/agent.py` save sites,
  `_persist_assistant_detached` (with `team`) and `automation/turns.py`; preferred by
  `usage/summary.py` (and so `/usage` and the daily spend cap's "today") and by
  `format_turn_usage_line` (the Telegram and Slack reply footer, via the outcome's `cost_usd`;
  `cards.usage_line` shows none when no model ran). Tests: `test_usage.py`,
  `test_daily_spend_cap.py`, `test_background_model.py`, `test_team_tiers_budget.py`.
- Cheap model for background runs (backlog B6): `backend/services/automation/turns.py`
  (`UnattendedTurnRunner._background_model`, `team_settings`, wired with the agent_team settings in
  `api/routes/agent.build_unattended_runner`). A scheduled or trigger run asks the scheduled_tasks
  `background_model` when set, else `Tiers(...).model("cheap")` (agent_team `cheap_model`
  honoured; Ollama keeps its model), resolved inside the run's error handling (no provider = a
  `not_configured` run); a provider failure (unreachable, 404, 408, 429, 5xx; not a refused key,
  nor an error raised after billing) before any tool call was recorded or token billed retries the
  turn once on the chat model. Unattended runs never use model failover. Errands keep the chat
  model. Setting default in
  `SCHEDULE_SETTINGS_DEFAULTS`; "Background model" field in `CapabilitySettings.tsx`. Tests:
  `test_background_model.py`.
- Daily spend cap (backlog B2; capability `daily_spend_cap`, on, low risk; setting
  `daily_limit_cents`, default 500 = $5 per person per day): `backend/services/usage/budget.py`
  (`daily_budget` = the `/usage` "today" figure from midnight in `users.timezone`, else UTC, and
  the limit, or None while the switch is off; `budget_text`, `refusal_text`, `warning_text`,
  `warn_now` with its in-memory once-a-day record, `budget_replier` for the chat channels).
  `runtime.py`: `use_daily_budget` (wired in `main.py`), and `chat` refuses a turn at or over the
  limit before any model call (not a team member's or apply turn) with the fixed sentence and one
  `daily_budget_reached` row (blocked), `unattended_stop="daily_budget"`. A turn resumed after an
  approval is checked too: the approved call has run, and over the limit the follow-up is "Done:
  <action>. You've reached today's AI budget …, so I've stopped there." (`stopped_there_text`).
  `_with_budget_warning` adds the 80% line once a day. Background runs:
  `UnattendedTurnRunner._run` asks `runtime.daily_budget_reached` before it writes the run's
  conversation and returns `skipped_daily_budget` with `skip_text` as its reply, which the
  schedule (`_budget_notice`, once per 24 h), trigger (`_suppress`, note `daily_budget`) and errand
  sweepers send as their notice; the turn's own check is the backstop and maps to the same status.
  `/budget` in the web chat (`api/routes/agent._record_budget_command`), Telegram
  (`_handle_budget`) and Slack (the "budget" keyword); Telegram's `/usage` counts today in the same
  zone (`budget.person_zone`). Not capped: spend outside chat turns, which `/usage` does not count
  either: the `complete_once` callers (`/scam` checks, mail-scan reviews, the briefing overview,
  voice-note transcription, the errand finder). Frontend: the `daily_spend_cap` group in
  `CapabilitySettings.tsx`. Tests: `test_daily_spend_cap.py`, and the daily-budget tests in
  `test_schedule_sweeper.py`, `test_trigger_service.py`, `test_errand_runs.py`.
- Memory provenance: `memories.origin` (owner, agent, untrusted, system; migration
  `0039_memory_origin` maps old rows from `source`) and `origin_detail`.
  `services/agent/taint.py` `read_place` names where an untrusted result came from (the `url`'s
  host, IDNA-encoded and only `[a-z0-9.-]`, else "a web page"; else the app; none for the owner's
  own records, `_OWN_FAMILIES`, or a failed result holding only Crawler's error words) and
  `TaintTracker` keeps every place once, in read order (`read_label`: "a and b", "a and 2 other
  places", at most 120 characters), so a page cannot hide behind a later trusted read. A card's
  places ride to the turn resumed after its approval (`AgentRuntime._card_places`, in memory;
  `ApprovedStep.read_places`). The label is best effort within that turn chain: words carried
  through the owner's own stores (say `study.save` then `study.review`) are not traced. The
  runtime adds the label to a `memory.remember` card as `_read_from` after the bind (never from
  the model: the toolkit refuses the key), and `_card_risk_note` gives the fixed "Proposed after
  reading …" note; `plain_place` strips control and format characters wherever a place is shown
  (the note, the memory block). The Memory routes write
  "owner" (an edit of the words too); any other writer gets "system". The key is hidden on every
  card (`cards.card_arguments`, Telegram's `_RESERVED_KEY_TOOLS`, `approvalArguments.ts`).
  Tests: `test_memory_origin.py`, `Memory.test.tsx`.
- Team proposal audit: `services/agent/team/orchestrator._apply` writes `team_proposal`
  (approved) for a proposal that ran, waits on its card or whose apply turn broke
  (`_APPLIED_STATES`), and `team_proposal_refused` (blocked, `services/audit._EVENT_STATUS`)
  for one the checker refused, a stop or a policy skipped, or a duplicate. Tests:
  `test_team_orchestrator.py`.
