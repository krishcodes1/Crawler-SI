/**
 * CapabilitySettings: the per-capability settings under a Permissions row — the spending caps of
 * `purchases`, the shared budgets and background model of `scheduled_tasks`, the minutes and days of
 * `video_transcripts`, the per-person limits of `knowledge_base` and the security checks' caps
 * (`mail_scam_scan`, `scam_check`, `link_reputation`, `file_reputation`), the agent team's
 * (`agent_team`) two spending limits and three model names, the backup provider and model of
 * `model_failover` and the per-person daily limit of `daily_spend_cap` — each field saved on blur —
 * and the browser `my_browser` ("Use my browser") works in, picked from the ones on this Mac.
 *
 * Why it exists: Turning a capability on is only half of the decision; how much it may spend or
 * keep is the other half and belongs right under that switch, where the messages that say "the
 * owner can change it in Settings → Permissions" send the owner. A capability without settings
 * renders nothing, so the list stays one component.
 */

import { useEffect, useId, useState } from "react";
import { getMyBrowsers } from "@/services/api";
import type { CapabilityStatus } from "@/types";

// How a field's number is shown and entered. The server stores whole numbers from 1 to 10,000
// (backend/services/installation.py SETTING_MIN / SETTING_MAX) and refuses anything else, so each
// kind keeps the page to the same bounds: "usd" is whole dollars, "cents" is stored in cents and
// shown in dollars ($0.01 to $100.00), "count" is a plain whole number.
// "text" is a model name: empty means automatic, and the server takes letters, digits and . _ : / -.
type Unit = "usd" | "cents" | "count" | "text";

interface SettingField {
  key: string;
  label: string;
  /** The backend default; the server merges defaults into `settings`, so this only covers a
   * response that predates them. */
  fallback: number | string;
  unit: Unit;
  /** What an empty text field says it means (default "Automatic"). */
  placeholder?: string;
}

interface SettingsGroup {
  fields: SettingField[];
  note: string;
}

// Keep each list in step with its backend defaults: PURCHASE_SETTINGS_DEFAULTS
// (services/capabilities/purchases.py), SCHEDULE_SETTINGS_DEFAULTS
// (services/capabilities/scheduled_tasks.py), VIDEO_SETTINGS_DEFAULTS
// (services/capabilities/video_transcripts.py), KNOWLEDGE_SETTINGS_DEFAULTS
// (services/knowledge/limits.py), and the security wave's MAIL_SCAN_SETTINGS_DEFAULTS
// (services/capabilities/mail_scam_scan.py), SCAM_CHECK_SETTINGS_DEFAULTS
// (services/capabilities/scam_check.py), LINK_REPUTATION_SETTINGS_DEFAULTS
// (services/capabilities/link_reputation.py) and FILE_REPUTATION_SETTINGS_DEFAULTS
// (services/capabilities/file_reputation.py), AGENT_TEAM_SETTINGS_DEFAULTS
// (services/capabilities/agent_team.py), FAILOVER_SETTINGS_DEFAULTS
// (services/capabilities/model_failover.py) and DAILY_SPEND_SETTINGS_DEFAULTS
// (services/capabilities/daily_spend_cap.py).
const SETTINGS: Record<string, SettingsGroup> = {
  purchases: {
    fields: [
      { key: "per_purchase_cap_usd", label: "Per purchase (USD)", fallback: 25, unit: "usd" },
      { key: "per_day_cap_usd", label: "Per day (USD)", fallback: 50, unit: "usd" },
    ],
    note:
      "Crawler refuses a checkout above these. The per-day figure counts every purchase whose " +
      "card was submitted in the last 24 hours, whether or not the shop confirmed it.",
  },
  scheduled_tasks: {
    fields: [
      { key: "run_cap_cents", label: "Per run (USD)", fallback: 5, unit: "cents" },
      { key: "day_cap_cents", label: "Per 24 hours (USD)", fallback: 25, unit: "cents" },
      { key: "runs_per_day", label: "Runs per 24 hours", fallback: 24, unit: "count" },
      {
        key: "background_model",
        label: "Background model",
        fallback: "",
        unit: "text",
        placeholder: "Automatic (cheaper)",
      },
    ],
    note:
      "Scheduled tasks and app-trigger task runs share these budgets for runs made while you are " +
      "away. A run stops at its per-run budget; once the last 24 hours reach the day's budget or " +
      "run count, runs are skipped (with one message) until they are under it again. These runs " +
      "use a cheaper model from your AI service unless you name one; if your AI service can't " +
      "run that model (it is down, busy or doesn't have it) before the run has done anything, " +
      "the run is tried once on your chat model. Errands use your chat model.",
  },
  video_transcripts: {
    fields: [
      { key: "video_minutes_per_call", label: "Minutes per request", fallback: 45, unit: "count" },
      { key: "video_minutes_per_day", label: "Minutes per day", fallback: 240, unit: "count" },
      { key: "keep_transcripts_days", label: "Keep transcripts (days)", fallback: 14, unit: "count" },
    ],
    note:
      "Minutes of YouTube video the chat's Gemini model watches: at most this much per request " +
      "and per day (the day resets at 00:00 UTC). Saved transcripts are deleted after the days " +
      "kept.",
  },
  knowledge_base: {
    fields: [
      { key: "documents_per_user", label: "Documents per person", fallback: 400, unit: "count" },
      { key: "text_mb_per_user", label: "Text per person (MB)", fallback: 25, unit: "count" },
      { key: "file_mb", label: "Largest file (MB)", fallback: 25, unit: "count" },
      {
        key: "embed_ktokens_per_day",
        label: "Meaning index per day (thousand tokens)",
        fallback: 1000,
        unit: "count",
      },
    ],
    note:
      "Limits for each person's saved documents. The last one caps how much text a day is sent " +
      "to build the search-by-meaning index.",
  },
  // Security wave (security10): the security checks' caps and limits.
  mail_scam_scan: {
    fields: [
      {
        key: "ai_reviews_per_day",
        label: "AI reviews per day (per person)",
        fallback: 20,
        unit: "count",
      },
      { key: "keep_alerts_days", label: "Keep alerts (days)", fallback: 30, unit: "count" },
    ],
    note:
      "Every new email is checked on this computer. Only the ones that look wrong are sent to the " +
      "AI provider for a second opinion, at most this many per person per day (the day resets at " +
      "00:00 UTC); past that, alerts use Crawler's own checks only. Alerts are deleted after the " +
      "days kept.",
  },
  scam_check: {
    fields: [
      {
        key: "checks_per_day",
        label: "Scam checks per person per day",
        fallback: 30,
        unit: "count",
      },
    ],
    note:
      "Checks from Telegram, Slack, a chat's /scam and the Security page that ask your AI " +
      "provider to look. Checks the model makes during a chat are not counted.",
  },
  link_reputation: {
    fields: [
      { key: "lookups_per_minute", label: "Lookups per minute", fallback: 60, unit: "count" },
      { key: "lookups_per_day", label: "Lookups per 24 hours", fallback: 2000, unit: "count" },
    ],
    note:
      "Lookups Crawler may make with your Google key. Google also applies your Cloud project's " +
      "quota; when either runs out, links are checked on this computer only and cards say so. " +
      "Background mail checks use at most half of these limits.",
  },
  file_reputation: {
    fields: [
      { key: "lookups_per_minute", label: "Lookups per minute", fallback: 4, unit: "count" },
      { key: "lookups_per_day", label: "Lookups per day", fallback: 500, unit: "count" },
      {
        key: "automatic_lookups_per_day",
        label: "Automatic checks per day",
        fallback: 100,
        unit: "count",
      },
      {
        key: "lookups_per_user_per_day",
        label: "Lookups per person per day",
        fallback: 100,
        unit: "count",
      },
    ],
    note:
      "VirusTotal's free public key allows 4 lookups a minute and 500 a day. Automatic checks " +
      "(uploads, email attachments) stop at their own share so you can always check a file " +
      "yourself.",
  },
  agent_team: {
    fields: [
      { key: "live_limit_cents", label: "Live task limit (USD)", fallback: 25, unit: "cents" },
      { key: "background_limit_cents", label: "Background task limit (USD)", fallback: 15, unit: "cents" },
      { key: "cheap_model", label: "Cheap model", fallback: "", unit: "text" },
      { key: "standard_model", label: "Standard model", fallback: "", unit: "text" },
      { key: "strong_model", label: "Strong model", fallback: "", unit: "text" },
    ],
    note:
      "Most of a team's spend is its workers; each limit is the most one task may cost. Leave a " +
      "model blank for Automatic, which picks a model from your provider for that tier.",
  },
  model_failover: {
    fields: [
      {
        key: "fallback_provider",
        label: "Backup provider",
        fallback: "",
        unit: "text",
        placeholder: "None (e.g. anthropic)",
      },
      { key: "fallback_model", label: "Backup model", fallback: "", unit: "text", placeholder: "None" },
    ],
    note:
      "Fill in both to turn this on. The backup needs its own key in Settings. Only chat replies " +
      "switch, and only when your AI service is down, busy or refuses your key; a message it " +
      "turns down (too long, or blocked) shows its error as before. After a failure, Crawler " +
      "uses only the backup for a while before trying your main AI service again. Scheduled " +
      "tasks, app triggers and errands don't switch. A local Ollama model never switches to an " +
      "online service, Ollama's cloud models included.",
  },
  daily_spend_cap: {
    fields: [
      { key: "daily_limit_cents", label: "Per person per day (USD)", fallback: 500, unit: "cents" },
    ],
    note:
      "Counts everything a person's chats and background tasks used today, as /usage shows it. " +
      "At 80% they get one warning; at the limit Crawler stops answering them until midnight " +
      "their time. Anyone can send /budget to see where they are.",
  },
};

// The server's bounds (SETTING_MIN / SETTING_MAX), in each unit.
const SETTING_MIN = 1;
const SETTING_MAX = 10000;
const BOUNDS: Record<Unit, string> = {
  usd: "Enter a whole number of dollars between $1 and $10,000.",
  cents: "Enter an amount between $0.01 and $100.00.",
  count: "Enter a whole number from 1 to 10,000.",
  text: "Use letters, digits and . _ : / - only (100 characters at most), or leave it blank.",
};
const MODEL_NAME = /^[A-Za-z0-9._:/-]{0,100}$/;

const inputStyle = {
  background: "var(--bg-input)",
  border: "1px solid var(--claw-border)",
  color: "var(--text-primary)",
};

function stored(
  settings: Record<string, unknown> | undefined,
  key: string,
  fallback: number | string,
): number | string {
  const value = settings?.[key];
  if (typeof fallback === "string") return typeof value === "string" ? value : fallback;
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

/** What the field shows for a stored value. */
function shown(stored: number | string, unit: Unit): string {
  if (typeof stored === "string") return stored;
  return unit === "cents" ? (stored / 100).toFixed(2) : String(stored);
}

/** The stored value for what was typed, or null when the server would refuse it. */
function parsed(text: string, unit: Unit): number | string | null {
  const trimmed = text.trim();
  if (unit === "text") return MODEL_NAME.test(trimmed) ? trimmed : null;
  if (trimmed === "") return null;
  const value = Number(trimmed);
  if (!Number.isFinite(value)) return null;
  // Dollars and cents both end up a whole number of the stored unit; an
  // amount with a fraction of a cent (or of a dollar, or of a count) is refused.
  const scaled = unit === "cents" ? value * 100 : value;
  const whole = Math.round(scaled);
  if (Math.abs(scaled - whole) > 1e-6) return null;
  return whole >= SETTING_MIN && whole <= SETTING_MAX ? whole : null;
}

interface SettingInputProps {
  field: SettingField;
  stored: number | string;
  editable: boolean;
  onCommit: (value: number | string) => void;
}

function SettingInput({ field, stored, editable, onCommit }: SettingInputProps) {
  const id = useId();
  const errorId = useId();
  // null while the field is not being edited, so the value the server holds
  // shows through (including one it just saved) without an effect copying it
  // into local state; a draft exists only between the first keystroke and blur.
  const [draft, setDraft] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const money = field.unit === "usd" || field.unit === "cents";
  const text = field.unit === "text";

  const commit = () => {
    if (draft === null) return;
    setDraft(null);
    const value = parsed(draft, field.unit);
    if (value === null) {
      setError(BOUNDS[field.unit]);
      return;
    }
    setError(null);
    // A blur that changed nothing must not send a request — the row's busy
    // state would flash on every tab through the form.
    if (value !== stored) onCommit(value);
  };

  return (
    <div>
      <label
        htmlFor={id}
        className="block text-xs font-medium mb-1"
        style={{ color: "var(--text-secondary)" }}
      >
        {field.label}
      </label>
      <div className="relative">
        {money && (
          <span
            aria-hidden
            className="absolute left-3 top-1/2 -translate-y-1/2 text-sm"
            style={{ color: "var(--text-muted)" }}
          >
            $
          </span>
        )}
        <input
          id={id}
          {...(text
            ? { type: "text", placeholder: field.placeholder ?? "Automatic", maxLength: 200, spellCheck: false }
            : {
                type: "number",
                inputMode: field.unit === "count" ? "numeric" : "decimal",
                min: field.unit === "cents" ? SETTING_MIN / 100 : SETTING_MIN,
                max: field.unit === "cents" ? SETTING_MAX / 100 : SETTING_MAX,
                step: field.unit === "cents" ? 0.01 : 1,
              })}
          value={draft ?? shown(stored, field.unit)}
          disabled={!editable}
          aria-invalid={error ? true : undefined}
          aria-describedby={error ? errorId : undefined}
          onChange={(e) => setDraft(e.target.value)}
          onBlur={commit}
          onKeyDown={(e) => {
            if (e.key === "Enter") e.currentTarget.blur();
          }}
          className={`w-full ${money ? "pl-7" : "pl-3"} pr-3 py-2 rounded-[10px] text-sm outline-none mono-num disabled:opacity-50`}
          style={inputStyle}
        />
      </div>
      {error && (
        <p id={errorId} role="alert" className="text-xs mt-1" style={{ color: "var(--accent-danger)" }}>
          {error}
        </p>
      )}
    </div>
  );
}

export interface CapabilitySettingsProps {
  item: CapabilityStatus;
  editable: boolean;
  /** Called with the one field that changed, e.g. `{ per_day_cap_usd: 80 }`. */
  onChange: (patch: Record<string, number | string>) => void;
}

/**
 * The settings under a capability's row. Each field saves on its own when it
 * loses focus (or on Enter) and only when its value actually changed; a blank
 * entry, a fraction the unit cannot hold, or a value outside the server's
 * bounds is refused here and the stored value shown again, so the server
 * never sees a value it would 422.
 */
export default function CapabilitySettings({ item, editable, onChange }: CapabilitySettingsProps) {
  if (item.key === "my_browser") return <BrowserPicker item={item} editable={editable} onChange={onChange} />;
  const group = SETTINGS[item.key];
  if (!group) return null;
  return (
    <div className="mt-3">
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
        {group.fields.map((field) => (
          <SettingInput
            key={field.key}
            field={field}
            stored={stored(item.settings, field.key, field.fallback)}
            editable={editable}
            onCommit={(value) => onChange({ [field.key]: value })}
          />
        ))}
      </div>
      <p className="text-xs mt-2" style={{ color: "var(--text-muted)" }}>
        {group.note}
      </p>
    </div>
  );
}

// "default" is the Mac's default browser (services/capabilities/my_browser.py).
const MAC_DEFAULT = "default";

/**
 * Which browser "Use my browser" works in: the Mac's default one, or one of
 * the browsers the server found installed. Saved as soon as it is picked.
 */
function BrowserPicker({ item, editable, onChange }: CapabilitySettingsProps) {
  const id = useId();
  const noteId = useId();
  const [found, setFound] = useState<{ key: string; label: string }[]>([]);
  const [defaultLabel, setDefaultLabel] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    getMyBrowsers()
      .then((data) => {
        if (!live) return;
        setFound(data.browsers);
        setDefaultLabel(data.browsers.find((b) => b.key === data.default)?.label ?? null);
      })
      .catch(() => undefined); // the Mac default stays offered
    return () => {
      live = false;
    };
  }, []);
  const chosen = typeof item.settings?.browser === "string" ? item.settings.browser : MAC_DEFAULT;
  const options = [
    { key: MAC_DEFAULT, label: defaultLabel ? `Your Mac's default (${defaultLabel})` : "Your Mac's default" },
    ...found,
  ];
  if (!options.some((o) => o.key === chosen)) options.push({ key: chosen, label: chosen });
  return (
    <div className="mt-3">
      <label htmlFor={id} className="block text-xs font-medium mb-1" style={{ color: "var(--text-secondary)" }}>
        Browser
      </label>
      <select
        id={id}
        value={chosen}
        disabled={!editable}
        aria-describedby={noteId}
        onChange={(e) => onChange({ browser: e.target.value })}
        className="w-full sm:w-1/2 px-3 py-2 rounded-[10px] text-sm outline-none disabled:opacity-50"
        style={inputStyle}
      >
        {options.map((o) => (
          <option key={o.key} value={o.key}>
            {o.label}
          </option>
        ))}
      </select>
      <p id={noteId} className="text-xs mt-2" style={{ color: "var(--text-muted)" }}>
        The first time, macOS asks once whether Crawler may control this browser (Automation). Say
        OK so Crawler can see which page is open.
      </p>
    </div>
  );
}
