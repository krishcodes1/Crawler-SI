/**
 * Automations page: the signed-in user's scheduled tasks (create, run now, pause or resume,
 * delete, webhook on/new token/off), reminders (add, cancel) and app triggers (pause or resume,
 * delete). A task can be a heartbeat (every few minutes inside a daily window, overnight allowed,
 * quiet unless something needs the user), run only from its webhook or a hook, and also run when
 * Crawler starts or after another task finishes.
 *
 * Why it exists: these run on the user's behalf while they are away, and until now they could only
 * be seen and changed from the chat. Triggers are still created in the chat, where the approval card
 * shows the whole rule. Every refusal (the switch is off, a rule, a taken name) is the server's own
 * sentence. A heartbeat's runs per day are shown against the daily run limit before it is saved,
 * because quiet runs still count; a webhook token is shown once, on its row.
 */

import { useEffect, useState, type FormEvent, type ReactNode } from "react";
import { Bell, CalendarClock, Copy, History, Loader2, MessageSquare, Pause, Play, Plus, RefreshCw, Trash2, Webhook, WebhookOff, Zap } from "lucide-react";
import type { Reminder, ScheduleFreq, ScheduledTask, ScheduleTool, TriggerItem, TriggerRun, WebhookToken } from "@/types";
import {
  browserTimeZone,
  cancelReminder,
  askAboutEveryText,
  createIMessageTrigger,
  createReminder,
  createSchedule,
  deleteSchedule,
  deleteTrigger,
  disableWebhook,
  enableWebhook,
  getCapabilities,
  listReminders,
  listScheduleTools,
  listSchedules,
  listTriggerRuns,
  listTriggers,
  runScheduleNow,
  setSchedulePaused,
  setTriggerAutopilot,
  setTriggerPaused,
} from "@/services/api";
import ConfirmDialog from "@/components/ConfirmDialog";
import { ErrorAlert, ResultLine } from "@/components/FormFeedback";
import {
  errorText,
  inputCls,
  inputStyle,
  labelCls,
  panelStyle,
  primaryCls,
  primaryStyle,
  secondaryCls,
  secondaryStyle,
} from "@/components/formStyles";

const FREQS: { value: ScheduleFreq; label: string }[] = [
  { value: "once", label: "Once" },
  { value: "daily", label: "Every day" },
  { value: "weekdays", label: "Every weekday" },
  { value: "weekly", label: "Every week" },
  { value: "monthly", label: "Every month" },
  { value: "interval", label: "Heartbeat (every few minutes)" },
  { value: "event", label: "Only from its webhook or a hook" },
];
const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
// The server's limit on read tools per task (MAX_READ_TOOLS in services/tools/schedule.py).
const MAX_TOOLS = 8;
// Heartbeat choices; hourly by default (HEARTBEAT_MINUTES in services/scheduler/recurrence.py).
const EVERY = [15, 30, 60, 120, 240];
const DEFAULT_EVERY = 60;
// The default runs per 24 hours (SCHEDULE_SETTINGS_DEFAULTS in services/capabilities/scheduled_tasks.py).
const DEFAULT_RUNS_CAP = 24;
const STARTED = "crawler.started";
const FINISHED = "task.finished:";

function everyLabel(minutes: number): string {
  return minutes < 60 ? `${minutes} minutes` : minutes === 60 ? "hour" : `${minutes / 60} hours`;
}

/** Runs a day of a heartbeat: from (inclusive) to until (exclusive), past midnight when until is
 *  earlier, as services/scheduler/recurrence.next_after counts them. */
function runsPerDay(from: string, until: string, every: number): number {
  const minutes = (t: string) => Number(t.slice(0, 2)) * 60 + Number(t.slice(3, 5));
  return Math.ceil((((minutes(until) - minutes(from)) % 1440) + 1440) % 1440 / every);
}

function hookWords(hooks: string[], tasks: ScheduledTask[]): string {
  return hooks
    .map((h) => (h === STARTED ? "when Crawler starts" : `after "${tasks.find((t) => FINISHED + t.id === h)?.label ?? "another task"}"`))
    .join(" and ");
}

type Target = { kind: "task" | "reminder" | "trigger"; id: string; label: string };

const CONFIRM: Record<Target["kind"], { title: string; message: (label: string) => string; label: string }> = {
  task: {
    title: "Delete this task?",
    message: (label) => `"${label}" won't run again and its webhook stops working. Its past results stay in its conversation.`,
    label: "Delete",
  },
  trigger: {
    title: "Delete this trigger?",
    message: (label) => `"${label}" stops watching. Its past results stay in its conversation.`,
    label: "Delete",
  },
  reminder: {
    title: "Cancel this reminder?",
    message: (label) => `You won't be reminded about "${label}".`,
    label: "Cancel reminder",
  },
};

interface Data {
  tasks: ScheduledTask[];
  reminders: Reminder[];
  triggers: TriggerItem[];
}

function words(name: string): string {
  return name.replace(/_/g, " ");
}

function Loading() {
  return (
    <p role="status" className="text-sm" style={{ color: "var(--text-muted)" }}>
      Loading…
    </p>
  );
}

function Section({ icon, title, action, children }: { icon: ReactNode; title: string; action?: ReactNode; children: ReactNode }) {
  return (
    <section className="rounded-[14px] p-6" style={panelStyle}>
      <div className="flex items-center justify-between gap-3 mb-4 flex-wrap">
        <h2 className="flex items-center gap-2">
          {icon}
          {title}
        </h2>
        {action}
      </div>
      {children}
    </section>
  );
}

function Row({
  title,
  status,
  lines,
  actions,
  children,
}: {
  title: string;
  status?: string;
  lines: (string | false | null | undefined)[];
  actions: ReactNode;
  children?: ReactNode;
}) {
  return (
    <li
      className="rounded-[10px] px-4 py-3 flex items-start gap-3 flex-wrap"
      style={{ background: "var(--claw-surface)", border: "1px solid var(--claw-border)" }}
    >
      <div className="flex-1 min-w-0">
        <div className="flex items-center gap-2 flex-wrap">
          <span className="text-sm font-medium" style={{ color: "var(--text-primary)" }}>
            {title}
          </span>
          {status && (
            <span
              className="mono-tag px-2 py-0.5 rounded-[6px]"
              style={{
                color: status === "active" ? "var(--accent-success)" : status === "error" ? "var(--accent-danger)" : "var(--text-muted)",
                border: "1px solid currentColor",
              }}
            >
              {status}
            </span>
          )}
        </div>
        {lines.filter(Boolean).map((line, i) => (
          <p key={i} className="text-xs mt-1 break-words" style={{ color: "var(--text-secondary)" }}>
            {line}
          </p>
        ))}
      </div>
      <div className="flex items-center gap-1 shrink-0">{actions}</div>
      {children && <div className="w-full">{children}</div>}
    </li>
  );
}

function IconButton({ label, onClick, disabled, danger, children }: { label: string; onClick: () => void; disabled?: boolean; danger?: boolean; children: ReactNode }) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      onClick={onClick}
      disabled={disabled}
      className="tap-target p-1.5 rounded-[6px] disabled:opacity-50"
      style={{ color: danger ? "var(--accent-danger)" : "var(--text-muted)" }}
    >
      {children}
    </button>
  );
}

function Empty({ children }: { children: ReactNode }) {
  return (
    <p className="text-sm py-4" style={{ color: "var(--text-muted)" }}>
      {children}
    </p>
  );
}

function NewTaskForm({ onDone, tasks }: { onDone: () => void; tasks: ScheduledTask[] }) {
  const zone = browserTimeZone();
  const [label, setLabel] = useState("");
  const [prompt, setPrompt] = useState("");
  const [freq, setFreq] = useState<ScheduleFreq>("weekdays");
  const [time, setTime] = useState("08:00");
  const [every, setEvery] = useState(DEFAULT_EVERY);
  const [until, setUntil] = useState("22:00");
  const [runsCap, setRunsCap] = useState(DEFAULT_RUNS_CAP);
  const [onStart, setOnStart] = useState(false);
  const [after, setAfter] = useState("");
  const [days, setDays] = useState<string[]>(["mon"]);
  const [dayOfMonth, setDayOfMonth] = useState(1);
  const [date, setDate] = useState("");
  const [tools, setTools] = useState<ScheduleTool[] | null>(null);
  const [picked, setPicked] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    listScheduleTools()
      .then(setTools)
      .catch((err) => setError(errorText(err, "Could not load what a task may read.")));
    // The owner's runs-per-day limit; the default stands in when it can't be read.
    getCapabilities()
      .then((caps) => {
        const cap = Number(caps.find((c) => c.key === "scheduled_tasks")?.settings?.runs_per_day);
        if (cap > 0) setRunsCap(cap);
      })
      .catch(() => undefined);
  }, []);
  const runs = runsPerDay(time, until, every);
  const prompts = tasks.filter((t) => t.kind === "prompt");

  const groups = new Map<string, ScheduleTool[]>();
  for (const tool of tools ?? []) {
    const app = tool.name.split(".")[0];
    groups.set(app, [...(groups.get(app) ?? []), tool]);
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    const hooks = [...(onStart ? [STARTED] : []), ...(after ? [FINISHED + after] : [])];
    try {
      await createSchedule({
        label: label.trim(),
        prompt: prompt.trim(),
        freq,
        ...(freq === "event" ? {} : { time }),
        tools: picked,
        ...(freq === "interval" ? { every_minutes: every, until, quiet: true } : {}),
        ...(freq === "weekly" ? { days } : {}),
        ...(freq === "monthly" ? { day_of_month: dayOfMonth } : {}),
        ...(freq === "once" ? { date } : {}),
        ...(hooks.length ? { hooks } : {}),
        ...(zone ? { timezone: zone } : {}),
      });
      onDone();
    } catch (err) {
      setError(errorText(err, "The task was not saved."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={submit} className="space-y-4 mb-5 rounded-[10px] p-4" style={{ border: "1px solid var(--claw-border)" }}>
      {error && <ErrorAlert>{error}</ErrorAlert>}
      <div>
        <label htmlFor="task-label" className={labelCls}>
          Name
        </label>
        <input id="task-label" required maxLength={80} value={label} onChange={(e) => setLabel(e.target.value)} placeholder="Canvas summary" className={inputCls} style={inputStyle} />
      </div>
      <div>
        <label htmlFor="task-prompt" className={labelCls}>
          What should Crawler do?
        </label>
        <textarea
          id="task-prompt"
          required
          maxLength={2000}
          rows={3}
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
          placeholder="List everything due on Canvas in the next 3 days, grouped by course."
          className={`${inputCls} resize-y`}
          style={inputStyle}
        />
      </div>
      <div className="flex gap-3 flex-wrap">
        <div>
          <label htmlFor="task-freq" className={labelCls}>
            Repeat
          </label>
          <select id="task-freq" value={freq} onChange={(e) => setFreq(e.target.value as ScheduleFreq)} className={inputCls} style={inputStyle}>
            {FREQS.map((f) => (
              <option key={f.value} value={f.value}>
                {f.label}
              </option>
            ))}
          </select>
        </div>
        {freq === "once" && (
          <div>
            <label htmlFor="task-date" className={labelCls}>
              Date
            </label>
            <input id="task-date" type="date" required value={date} onChange={(e) => setDate(e.target.value)} className={inputCls} style={inputStyle} />
          </div>
        )}
        {freq === "monthly" && (
          <div>
            <label htmlFor="task-dom" className={labelCls}>
              Day of the month
            </label>
            <select id="task-dom" value={dayOfMonth} onChange={(e) => setDayOfMonth(Number(e.target.value))} className={inputCls} style={inputStyle}>
              {Array.from({ length: 31 }, (_, i) => i + 1).map((d) => (
                <option key={d} value={d}>
                  {d}
                </option>
              ))}
              <option value={-1}>Last day</option>
            </select>
          </div>
        )}
        {freq === "interval" && (
          <div>
            <label htmlFor="task-every" className={labelCls}>
              Every
            </label>
            <select id="task-every" value={every} onChange={(e) => setEvery(Number(e.target.value))} className={inputCls} style={inputStyle}>
              {EVERY.map((m) => (
                <option key={m} value={m}>
                  {everyLabel(m)}
                </option>
              ))}
            </select>
          </div>
        )}
        {freq !== "event" && (
          <div>
            <label htmlFor="task-time" className={labelCls}>
              {freq === "interval" ? "From" : "Time"}
              {zone ? ` (${zone})` : ""}
            </label>
            <input id="task-time" type="time" required value={time} onChange={(e) => setTime(e.target.value)} className={inputCls} style={inputStyle} />
          </div>
        )}
        {freq === "interval" && (
          <div>
            <label htmlFor="task-until" className={labelCls}>
              Until
            </label>
            <input id="task-until" type="time" required value={until} onChange={(e) => setUntil(e.target.value)} className={inputCls} style={inputStyle} />
          </div>
        )}
      </div>
      {freq === "interval" && (
        <p aria-live="polite" className="text-xs" style={{ color: runs > runsCap ? "var(--accent-danger)" : "var(--text-muted)" }}>
          About {runs} runs a day ({until < time ? "overnight, " : ""}it only messages you when something needs you). Your limit
          is {runsCap} runs a day across all scheduled tasks
          {runs > runsCap ? ", so this would go over it and later runs would be skipped. Run it less often or shorten the window" : ""}.
          Quiet runs still count toward the run limit and the daily budget: each one asks your AI model. It skips a run
          while you're in the middle of a chat with Crawler.
        </p>
      )}
      {freq === "event" && (
        <p className="text-xs" style={{ color: "var(--text-muted)" }}>
          Runs only when its webhook is called (turn it on from its row once it's saved) or a hook below fires it.
        </p>
      )}
      {freq === "weekly" && (
        <fieldset>
          <legend className={labelCls}>Days</legend>
          <div className="flex gap-3 flex-wrap">
            {DAYS.map((day) => (
              <label key={day} className="flex items-center gap-1.5 text-sm capitalize" style={{ color: "var(--text-secondary)" }}>
                <input
                  type="checkbox"
                  checked={days.includes(day)}
                  onChange={(e) => setDays(e.target.checked ? [...days, day] : days.filter((d) => d !== day))}
                />
                {day}
              </label>
            ))}
          </div>
        </fieldset>
      )}
      <fieldset>
        <legend className={labelCls}>
          What it may read ({picked.length}/{MAX_TOOLS})
        </legend>
        <p className="text-xs mb-2" style={{ color: "var(--text-muted)" }}>
          Each run can only use what you tick here.
        </p>
        {tools === null && !error && <Loading />}
        <div className="max-h-64 overflow-y-auto space-y-3">
          {[...groups].map(([app, items]) => (
            <div key={app}>
              <div className="eyebrow mb-1">{words(app)}</div>
              {items.map((tool) => {
                const checked = picked.includes(tool.name);
                return (
                  <label key={tool.name} className="flex items-start gap-2 text-sm py-0.5" style={{ color: "var(--text-primary)" }}>
                    <input
                      type="checkbox"
                      className="mt-1"
                      checked={checked}
                      disabled={!checked && picked.length >= MAX_TOOLS}
                      onChange={(e) => setPicked(e.target.checked ? [...picked, tool.name] : picked.filter((n) => n !== tool.name))}
                    />
                    <span className="min-w-0">
                      {words(tool.name.split(".")[1] ?? tool.name)}
                      <span className="block text-xs truncate" style={{ color: "var(--text-muted)" }} title={tool.description}>
                        {tool.description}
                      </span>
                    </span>
                  </label>
                );
              })}
            </div>
          ))}
        </div>
      </fieldset>
      <fieldset className="space-y-2">
        <legend className={labelCls}>Also run</legend>
        <label className="flex items-center gap-2 text-sm" style={{ color: "var(--text-primary)" }}>
          <input type="checkbox" checked={onStart} onChange={(e) => setOnStart(e.target.checked)} />
          When Crawler starts
        </label>
        {prompts.length > 0 && (
          <label className="flex items-center gap-2 text-sm flex-wrap" style={{ color: "var(--text-primary)" }}>
            After
            <select value={after} onChange={(e) => setAfter(e.target.value)} className="px-2 py-1 rounded-[8px] text-sm" style={inputStyle} aria-label="Run after this task">
              <option value="">no other task</option>
              {prompts.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.label}
                </option>
              ))}
            </select>
            finishes
          </label>
        )}
      </fieldset>
      <div className="flex gap-2">
        <button type="submit" disabled={busy} className={primaryCls} style={primaryStyle}>
          {busy ? <Loader2 className="w-4 h-4 animate-spin" /> : <Plus className="w-4 h-4" />}
          Save task
        </button>
        <button type="button" onClick={onDone} className={secondaryCls} style={secondaryStyle}>
          Cancel
        </button>
      </div>
    </form>
  );
}

/** A webhook's token, shown once on its task's row. */
function TokenPanel({ token }: { token: WebhookToken }) {
  const url = `${window.location.origin}${token.url}`;
  return (
    <div className="mt-3 rounded-[8px] p-3 text-xs space-y-2" style={{ background: "var(--claw-panel)", border: "1px solid var(--claw-border)", color: "var(--text-secondary)" }}>
      <p>Copy this now: the token is not shown again. Anything holding it can start this task, so keep it secret. Send a POST to:</p>
      <code className="block break-all">{url}</code>
      <code className="block break-all">Authorization: Bearer {token.token}</code>
      <p>
        Put the token in that header, never in the address. Each call answers with the id of the run it started; send an
        Idempotency-Key header so a retry gets the same run. Crawler listens on this computer only (127.0.0.1): to call it from
        another machine, use Tailscale or an SSH tunnel.
      </p>
      <button
        type="button"
        className={secondaryCls}
        style={secondaryStyle}
        onClick={() =>
          void navigator.clipboard?.writeText(
            `curl -X POST ${url} -H "Authorization: Bearer ${token.token}" -H "Content-Type: application/json" -d '{}'`,
          )
        }
      >
        <Copy className="w-4 h-4" aria-hidden /> Copy as curl
      </button>
    </div>
  );
}

const IMESSAGE = "imessage.received";
const AUTOPILOT_TASK = "When they ask for a restaurant table, book it and text them the restaurant, time, party size and confirmation.";

function NewIMessageTriggerForm({ onDone }: { onDone: () => void }) {
  const [label, setLabel] = useState("Dinner bookings");
  const [people, setPeople] = useState("");
  const [prompt, setPrompt] = useState(AUTOPILOT_TASK);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const senders = people.split(/[,\n]/).map((p) => p.trim()).filter(Boolean);
      await createIMessageTrigger({ label: label.trim(), senders, prompt: prompt.trim() });
      onDone();
    } catch (err) {
      setError(errorText(err, "The trigger was not saved."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={submit} className="space-y-4 mb-5 rounded-[10px] p-4" style={{ border: "1px solid var(--claw-border)" }}>
      {error && <ErrorAlert>{error}</ErrorAlert>}
      <div>
        <label htmlFor="imessage-label" className={labelCls}>
          Name
        </label>
        <input id="imessage-label" required maxLength={80} value={label} onChange={(e) => setLabel(e.target.value)} className={inputCls} style={inputStyle} />
      </div>
      <div>
        <label htmlFor="imessage-people" className={labelCls}>
          Who to listen to (phone numbers or emails, comma separated)
        </label>
        <input id="imessage-people" required value={people} onChange={(e) => setPeople(e.target.value)} placeholder="+1 555 123 4567, friend@example.com" className={inputCls} style={inputStyle} />
      </div>
      <div>
        <label htmlFor="imessage-prompt" className={labelCls}>
          What should Crawler do when they text you?
        </label>
        <textarea id="imessage-prompt" required maxLength={2000} rows={3} value={prompt} onChange={(e) => setPrompt(e.target.value)} className={`${inputCls} resize-y`} style={inputStyle} />
      </div>
      <div className="flex gap-2">
        <button type="submit" disabled={busy} className={primaryCls} style={primaryStyle}>
          {busy ? <Loader2 className="w-4 h-4 animate-spin" /> : <Plus className="w-4 h-4" />}
          Save trigger
        </button>
        <button type="button" onClick={onDone} className={secondaryCls} style={secondaryStyle}>
          Cancel
        </button>
      </div>
    </form>
  );
}

function RecentRuns({ id }: { id: string }) {
  const [runs, setRuns] = useState<TriggerRun[] | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    listTriggerRuns(id)
      .then(setRuns)
      .catch((err) => setError(errorText(err, "Could not load its runs.")));
  }, [id]);
  if (error) return <p className="text-xs mt-2" style={{ color: "var(--accent-danger)" }}>{error}</p>;
  if (runs === null) return <Loading />;
  if (runs.length === 0) return <p className="text-xs mt-2" style={{ color: "var(--text-muted)" }}>No runs yet.</p>;
  return (
    <ul className="text-xs mt-2 space-y-0.5" style={{ color: "var(--text-secondary)" }}>
      {runs.map((run) => (
        <li key={run.id}>
          {run.started_at ? new Date(run.started_at).toLocaleString() : "?"}: {words(run.status)} (${run.cost_usd.toFixed(2)})
        </li>
      ))}
    </ul>
  );
}

function NewReminderForm({ onDone }: { onDone: () => void }) {
  const [title, setTitle] = useState("");
  const [when, setWhen] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      // datetime-local is the browser's local time; the API takes an explicit instant.
      await createReminder({ title: title.trim(), due_at: new Date(when).toISOString() });
      setTitle("");
      setWhen("");
      onDone();
    } catch (err) {
      setError(errorText(err, "The reminder was not saved."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={submit} className="flex gap-2 flex-wrap items-end mb-4">
      <div className="flex-1 min-w-[200px]">
        <label htmlFor="reminder-title" className={labelCls}>
          Remind me to
        </label>
        <input id="reminder-title" required maxLength={200} value={title} onChange={(e) => setTitle(e.target.value)} placeholder="Submit the lab report" className={inputCls} style={inputStyle} />
      </div>
      <div>
        <label htmlFor="reminder-when" className={labelCls}>
          When
        </label>
        <input id="reminder-when" type="datetime-local" required value={when} onChange={(e) => setWhen(e.target.value)} className={inputCls} style={inputStyle} />
      </div>
      <button type="submit" disabled={busy} className={primaryCls} style={primaryStyle}>
        {busy ? <Loader2 className="w-4 h-4 animate-spin" /> : <Plus className="w-4 h-4" />}
        Add
      </button>
      {error && (
        <p role="alert" className="w-full text-xs" style={{ color: "var(--accent-danger)" }}>
          {error}
        </p>
      )}
    </form>
  );
}

export default function AutomationsPage() {
  const [data, setData] = useState<Data | null>(null);
  const [loadError, setLoadError] = useState("");
  const [reloadKey, setReloadKey] = useState(0);
  const [creating, setCreating] = useState(false);
  const [creatingText, setCreatingText] = useState(false);
  const [runsOf, setRunsOf] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [actionError, setActionError] = useState("");
  const [notice, setNotice] = useState("");
  const [target, setTarget] = useState<Target | null>(null);
  const [token, setToken] = useState<WebhookToken | null>(null);

  useEffect(() => {
    let cancelled = false;
    Promise.all([listSchedules(), listReminders(), listTriggers()])
      .then(([schedules, reminders, triggers]) => {
        if (cancelled) return;
        setData({ tasks: schedules.tasks, reminders, triggers });
        setLoadError("");
      })
      .catch((err) => {
        if (!cancelled) setLoadError(errorText(err, "Could not load your automations."));
      });
    return () => {
      cancelled = true;
    };
  }, [reloadKey]);

  const reload = () => setReloadKey((k) => k + 1);

  async function act(id: string, action: () => Promise<void>, done = "") {
    setBusyId(id);
    setActionError("");
    setNotice("");
    try {
      await action();
      setNotice(done);
      reload();
    } catch (err) {
      setActionError(errorText(err, "That didn't work. Try again."));
    } finally {
      setBusyId(null);
    }
  }

  async function confirmDelete() {
    if (!target) return;
    const remove = { task: deleteSchedule, reminder: cancelReminder, trigger: deleteTrigger }[target.kind];
    await remove(target.id);
    if (token?.task_id === target.id) setToken(null);
    setTarget(null);
    reload();
  }

  return (
    <div className="space-y-6 max-w-3xl">
      <div>
        <div className="eyebrow mb-2">While you're away</div>
        <h1 className="flex items-center gap-2.5" style={{ color: "var(--text-primary)" }}>
          <CalendarClock className="w-6 h-6" style={{ color: "var(--accent-primary)" }} />
          Automations
        </h1>
        <p className="text-sm mt-1.5" style={{ color: "var(--text-secondary)" }}>
          Tasks Crawler runs on a schedule, heartbeats that check in and only speak up when something needs
          you, tasks another app starts through a webhook, your reminders, and the app triggers you set up
          in chat. Results go to your Telegram and Slack and to a conversation here.
        </p>
      </div>

      {loadError && (
        <div role="alert" className="rounded-[10px] p-4 flex items-center justify-between gap-3 flex-wrap" style={{ background: "var(--fill-danger)", border: "1px solid var(--border-danger)" }}>
          <span className="text-sm" style={{ color: "var(--accent-danger)" }}>
            {loadError}
          </span>
          <button type="button" onClick={reload} className="inline-flex items-center gap-1.5 text-xs font-semibold" style={{ color: "var(--accent-danger)" }}>
            <RefreshCw className="w-3 h-3" /> Retry
          </button>
        </div>
      )}
      {actionError && <ErrorAlert>{actionError}</ErrorAlert>}
      {notice && <ResultLine ok>{notice}</ResultLine>}
      {!data && !loadError && <Loading />}

      {data && (
        <>
          <Section
            icon={<CalendarClock className="w-5 h-5" aria-hidden />}
            title="Scheduled tasks"
            action={
              !creating && (
                <button type="button" onClick={() => setCreating(true)} className={secondaryCls} style={secondaryStyle}>
                  <Plus className="w-4 h-4" /> New task
                </button>
              )
            }
          >
            {creating && (
              <NewTaskForm
                tasks={data.tasks}
                onDone={() => {
                  setCreating(false);
                  reload();
                }}
              />
            )}
            {data.tasks.length === 0 ? (
              <Empty>No scheduled tasks yet.</Empty>
            ) : (
              <ul className="space-y-2">
                {data.tasks.map((task) => (
                  <Row
                    key={task.id}
                    title={task.label}
                    status={task.status}
                    lines={[
                      `${task.schedule}${task.timezone ? ` (${task.timezone})` : ""}`,
                      task.quiet && "Heartbeat: only messages you when something needs you",
                      !!task.hooks?.length && `Also runs ${hookWords(task.hooks, data.tasks)}`,
                      task.webhook && "Webhook on",
                      task.next_run_local && `Next run: ${task.next_run_local}`,
                      task.last_run_local && `Last run: ${task.last_run_local}${task.last_status ? `, ${task.last_status}` : ""}`,
                      task.prompt,
                      task.last_error && `Problem: ${task.last_error}`,
                    ]}
                    actions={
                      <>
                        {task.kind === "prompt" && (
                          <IconButton
                            label={task.webhook ? `New webhook token for ${task.label}` : `Turn on webhook for ${task.label}`}
                            disabled={busyId === task.id}
                            onClick={() => void act(task.id, async () => setToken(await enableWebhook(task.id)))}
                          >
                            <Webhook className="w-3.5 h-3.5" />
                          </IconButton>
                        )}
                        {task.webhook && (
                          <IconButton
                            label={`Turn off webhook for ${task.label}`}
                            disabled={busyId === task.id}
                            onClick={() => {
                              if (token?.task_id === task.id) setToken(null);
                              void act(task.id, () => disableWebhook(task.id), "Webhook turned off.");
                            }}
                          >
                            <WebhookOff className="w-3.5 h-3.5" />
                          </IconButton>
                        )}
                        <IconButton
                          label={`Run ${task.label} now`}
                          disabled={busyId === task.id}
                          onClick={() =>
                            void act(task.id, () => runScheduleNow(task.id), `Started "${task.label}". The result arrives in your chats in a minute or two.`)
                          }
                        >
                          <Zap className="w-3.5 h-3.5" />
                        </IconButton>
                        <IconButton
                          label={task.status === "paused" ? `Resume ${task.label}` : `Pause ${task.label}`}
                          disabled={busyId === task.id}
                          onClick={() => void act(task.id, () => setSchedulePaused(task.id, task.status !== "paused"))}
                        >
                          {task.status === "paused" ? <Play className="w-3.5 h-3.5" /> : <Pause className="w-3.5 h-3.5" />}
                        </IconButton>
                        <IconButton label={`Delete ${task.label}`} danger onClick={() => setTarget({ kind: "task", id: task.id, label: task.label })}>
                          <Trash2 className="w-3.5 h-3.5" />
                        </IconButton>
                      </>
                    }
                  >
                    {token?.task_id === task.id && <TokenPanel token={token} />}
                  </Row>
                ))}
              </ul>
            )}
          </Section>

          <Section icon={<Bell className="w-5 h-5" aria-hidden />} title="Reminders">
            <NewReminderForm onDone={reload} />
            {data.reminders.length === 0 ? (
              <Empty>No reminders coming up.</Empty>
            ) : (
              <ul className="space-y-2">
                {data.reminders.map((reminder) => (
                  <Row
                    key={reminder.id}
                    title={reminder.title}
                    lines={[new Date(reminder.due_at).toLocaleString(), reminder.note]}
                    actions={
                      <IconButton label={`Cancel ${reminder.title}`} danger onClick={() => setTarget({ kind: "reminder", id: reminder.id, label: reminder.title })}>
                        <Trash2 className="w-3.5 h-3.5" />
                      </IconButton>
                    }
                  />
                ))}
              </ul>
            )}
          </Section>

          <Section
            icon={<MessageSquare className="w-5 h-5" aria-hidden />}
            title="Text autopilot"
            action={
              !creatingText && (
                <div className="flex gap-2">
                  {!data.triggers.some((t) => t.source === IMESSAGE && t.filters?.everyone) && (
                    <button
                      type="button"
                      disabled={busyId === "everyone"}
                      onClick={() => void act("everyone", askAboutEveryText, "Crawler now reads every one-on-one text and asks you before doing anything.")}
                      className={secondaryCls}
                      style={secondaryStyle}
                    >
                      <MessageSquare className="w-4 h-4" /> Ask me about every text
                    </button>
                  )}
                  <button type="button" onClick={() => setCreatingText(true)} className={secondaryCls} style={secondaryStyle}>
                    <Plus className="w-4 h-4" /> New iMessage trigger
                  </button>
                </div>
              )
            }
          >
            {creatingText && (
              <NewIMessageTriggerForm
                onDone={() => {
                  setCreatingText(false);
                  reload();
                }}
              />
            )}
            {data.triggers.filter((t) => t.source === IMESSAGE).length === 0 ? (
              <Empty>When someone you list texts you, Crawler does your task for it, like booking a table. Needs the Text autopilot switch in Settings.</Empty>
            ) : (
              <ul className="space-y-2">
                {data.triggers
                  .filter((t) => t.source === IMESSAGE)
                  .map((trigger) => (
                    <Row
                      key={trigger.id}
                      title={trigger.label}
                      status={trigger.status}
                      lines={[
                        trigger.filters?.everyone
                          ? "When anyone texts you one-on-one, Crawler works out what they want, gets it ready and asks you first."
                          : `When ${(trigger.filters?.senders ?? []).join(", ") || "someone you listed"} texts you: ${trigger.prompt ?? "runs a task"}`,
                        trigger.last_fired_at && `Last ran: ${new Date(trigger.last_fired_at).toLocaleString()}`,
                        trigger.last_error && `Problem: ${trigger.last_error}`,
                      ]}
                      actions={
                        <>
                          {!trigger.filters?.everyone && (
                          <label className="flex items-center gap-1.5 text-xs mr-2" style={{ color: "var(--text-secondary)" }} title="Crawler books a free table and texts them back without asking you. Anything that needs a card or deposit still waits for your approval.">
                            <input
                              type="checkbox"
                              checked={trigger.autopilot === true}
                              disabled={busyId === trigger.id}
                              onChange={(e) => void act(trigger.id, () => setTriggerAutopilot(trigger.id, e.target.checked))}
                            />
                            Book without asking
                          </label>
                          )}
                          <IconButton label={`Recent runs of ${trigger.label}`} onClick={() => setRunsOf(runsOf === trigger.id ? null : trigger.id)}>
                            <History className="w-3.5 h-3.5" />
                          </IconButton>
                          <IconButton
                            label={trigger.status === "paused" ? `Resume ${trigger.label}` : `Pause ${trigger.label}`}
                            disabled={busyId === trigger.id}
                            onClick={() => void act(trigger.id, () => setTriggerPaused(trigger.id, trigger.status !== "paused"))}
                          >
                            {trigger.status === "paused" ? <Play className="w-3.5 h-3.5" /> : <Pause className="w-3.5 h-3.5" />}
                          </IconButton>
                          <IconButton label={`Delete ${trigger.label}`} danger onClick={() => setTarget({ kind: "trigger", id: trigger.id, label: trigger.label })}>
                            <Trash2 className="w-3.5 h-3.5" />
                          </IconButton>
                        </>
                      }
                    />
                  ))}
              </ul>
            )}
            <p className="text-xs mt-3" style={{ color: "var(--text-muted)" }}>
              Book without asking: Crawler books a free table on OpenTable, Resy, Tock or SevenRooms and texts them
              back on its own; a card, deposit or fee still waits for your approval.
            </p>
            {runsOf && <RecentRuns id={runsOf} />}
          </Section>

          <Section icon={<Zap className="w-5 h-5" aria-hidden />} title="App triggers">
            {data.triggers.filter((t) => t.source !== IMESSAGE).length === 0 ? (
              <Empty>No triggers yet. Ask Crawler in chat, for example: "Tell me when a new Canvas grade is posted."</Empty>
            ) : (
              <ul className="space-y-2">
                {data.triggers.filter((t) => t.source !== IMESSAGE).map((trigger) => (
                  <Row
                    key={trigger.id}
                    title={trigger.label}
                    status={trigger.status}
                    lines={[
                      `When ${trigger.when}${trigger.account ? ` (${trigger.account})` : ""}: ${trigger.mode === "run_task" ? "runs a task" : "messages you"}`,
                      trigger.last_fired_at && `Last fired: ${new Date(trigger.last_fired_at).toLocaleString()}`,
                      trigger.last_error && `Problem: ${trigger.last_error}`,
                    ]}
                    actions={
                      <>
                        <IconButton
                          label={trigger.status === "paused" ? `Resume ${trigger.label}` : `Pause ${trigger.label}`}
                          disabled={busyId === trigger.id}
                          onClick={() => void act(trigger.id, () => setTriggerPaused(trigger.id, trigger.status !== "paused"))}
                        >
                          {trigger.status === "paused" ? <Play className="w-3.5 h-3.5" /> : <Pause className="w-3.5 h-3.5" />}
                        </IconButton>
                        <IconButton label={`Delete ${trigger.label}`} danger onClick={() => setTarget({ kind: "trigger", id: trigger.id, label: trigger.label })}>
                          <Trash2 className="w-3.5 h-3.5" />
                        </IconButton>
                      </>
                    }
                  />
                ))}
              </ul>
            )}
          </Section>
        </>
      )}

      <ConfirmDialog
        open={target !== null}
        danger
        title={target ? CONFIRM[target.kind].title : ""}
        message={target ? CONFIRM[target.kind].message(target.label) : ""}
        confirmLabel={target ? CONFIRM[target.kind].label : "Delete"}
        cancelLabel="Keep it"
        onCancel={() => setTarget(null)}
        onConfirm={confirmDelete}
      />
    </div>
  );
}
