/**
 * Chat page: the conversation list with search and paging, the streamed message thread with
 * tool-call, blocked-action and approval cards, and the composer.
 *
 * Why it exists: Streaming a turn, reconciling polled approvals, optimistic bubbles and retrying
 * failed turns all touch the same message state, so the page owns it.
 */

import { useCallback, useEffect, useEffectEvent, useRef, useState, type ReactNode } from "react";
import {
  Plus,
  Bot,
  User as UserIcon,
  CheckCircle2,
  XCircle,
  Shield,
  ShieldCheck,
  Timer,
  ChevronRight,
  ChevronDown,
  Loader2,
  Pencil,
  Trash2,
  AlertTriangle,
  RefreshCw,
  Search,
  X,
  PanelLeft,
  FileText,
} from "lucide-react";
import clsx from "clsx";
import type {
  CapabilityStatus,
  Conversation,
  FileAttachment,
  Message,
  ToolCall,
  PendingApproval,
  BlockedAction,
  TurnImage,
  User,
} from "@/types";
import {
  createConversation,
  decideApproval,
  deleteConversation,
  getConversation,
  getCapabilities,
  getConversations,
  getMe,
  getPendingApprovals,
  stopAgent,
  streamMessage,
  updateCapabilities,
  updateConversation,
} from "@/services/api";
import { forgetChatAsk, pendingChatAsk } from "@/services/chatAsk";
import ConfirmDialog from "@/components/ConfirmDialog";
import MarkdownMessage from "@/components/MarkdownMessage";
import ProviderErrorText from "@/components/ProviderErrorText";
import ToolScreenshot from "@/components/ToolScreenshot";
import { hasDroppedScreenshot } from "@/components/toolScreenshots";
import ApprovalPicture from "@/components/ApprovalPicture";
import PurchaseApproval from "@/components/PurchaseApproval";
import { ApprovalAsk, ApprovalDetailList, ApprovalMoreOptions } from "@/components/ApprovalDetails";
import SecurityNotes from "@/components/SecurityNotes";
import WeeklyAppButton, {
  HourlySiteButton,
  WeeklyAllowedNote,
  type ApprovalDecision,
  type WeeklyGrant,
} from "@/components/WeeklyAppButton";
import LowRiskGrantButton, {
  LowRiskAllowedNote,
  type LowRiskGrant,
} from "@/components/LowRiskGrantButton";
import ChatComposer from "@/components/ChatComposer";
import QuickAskChips from "@/components/QuickAskChips";
import { fileChipLabel } from "@/components/fileChips";
import TeamCard from "@/components/TeamCard";
import { DESKTOP_QUERY, useMediaQuery } from "@/hooks/useMediaQuery";
import { useFocusTrap } from "@/hooks/useFocusTrap";

const CONV_PAGE_SIZE = 50;
// The status line while a step runs that has no progress line of its own.
const WORKING_STATUS = "Working on it…";
const DEFAULT_TITLE = "New Conversation";
const AUTO_TITLE_MAX = 40;
// Approvals raised on another device/tab must show up here without a reload,
// but well inside the 15-minute approval TTL — 20s keeps the loop alive
// without hammering the API.
const APPROVAL_POLL_MS = 20_000;
// How close to the end of the thread still counts as "reading the latest".
// Roughly one line of text plus padding, so a reader who has nudged the
// scrollbar is not dragged back down by the next token.
const NEAR_BOTTOM_PX = 120;
// How long Stop waits for the server to end the turn (its "Stopped." reply
// and `done` frame) before it cuts the stream on this side instead.
const STOP_FALLBACK_MS = 10_000;

// Countdown helpers live in their own module (shared with Dashboard) so the
// Dashboard chunk doesn't drag in this whole page. Not re-exported from
// here: a page module that exports non-components loses Fast Refresh.
import { expiresInWords, useCountdown } from "./approvalCountdown";
import {
  ACT_PICTURE_ALT,
  PURCHASE_TOOL,
  isDetailsCard,
  isSentenceCard,
  stepLabel,
} from "./approvalArguments";

// Ids for optimistic bubbles, replaced by the server's ids once the turn is
// saved. They only have to be unique within this tab, so a counter does the
// job without reading the clock inside the component.
let tempIdSeq = 0;
function nextTempId(role: "user" | "asst"): string {
  tempIdSeq += 1;
  return `temp-${role}-${tempIdSeq}`;
}

function formatRelative(iso: string | undefined): string {
  if (!iso) return "";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return "";
  const diffSec = Math.max(0, Math.round((Date.now() - then) / 1000));
  if (diffSec < 60) return `${diffSec}s ago`;
  const diffMin = Math.round(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHr = Math.round(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h ago`;
  const diffDay = Math.round(diffHr / 24);
  if (diffDay < 7) return `${diffDay}d ago`;
  return new Date(iso).toLocaleDateString();
}

/**
 * Clock time on each bubble, with the full date in the tooltip and in the
 * machine-readable attribute — "2:14 PM" alone is ambiguous the moment a
 * thread spans midnight.
 */
function MessageTime({ iso, onAccent }: { iso?: string; onAccent?: boolean }) {
  if (!iso) return null;
  const when = new Date(iso);
  if (Number.isNaN(when.getTime())) return null;
  return (
    <time
      dateTime={iso}
      title={when.toLocaleString()}
      className="mono-tag block mt-1.5"
      style={{
        color: onAccent ? "var(--text-on-accent)" : "var(--text-muted)",
        // Quiet, but not below 4.5:1 against the accent fill behind it —
        // at 11px this is the smallest text in the thread.
        opacity: onAccent ? 0.9 : 1,
      }}
    >
      {when.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}
    </time>
  );
}

function ToolCallBadge({
  tc,
  screenshot,
  turnImages,
}: {
  tc: ToolCall;
  screenshot?: TurnImage;
  turnImages?: TurnImage[];
}) {
  // A screenshot shows as the image (live turn) or a note saying why not
  // (reloaded thread, or past the reply's limit), never as its JSON.
  const shot = screenshot !== undefined || hasDroppedScreenshot(tc.result);
  // The step in plain words ("Used the web"); its tool id and raw result
  // are one click away under "Technical details" for anyone who wants them.
  const label = (
    <>
      <CheckCircle2 className="w-3.5 h-3.5 shrink-0" style={{ color: "var(--accent-success)" }} aria-hidden />
      <span style={{ color: "var(--accent-success)" }} className="font-medium">
        {stepLabel(tc.name)}
      </span>
    </>
  );
  const chip = {
    background: "var(--fill-success)",
    border: "1px solid var(--border-success)",
  };
  if (shot) {
    return (
      <>
        <div className="text-xs flex items-center gap-2 px-3 py-2 rounded-[8px] w-fit max-w-full" style={chip}>
          {label}
        </div>
        <ToolScreenshot image={screenshot} turnImages={turnImages} />
      </>
    );
  }
  let raw: string;
  try {
    raw = typeof tc.result === "string" ? tc.result : (JSON.stringify(tc.result ?? "", null, 2) ?? "");
  } catch {
    raw = "";
  }
  return (
    <details className="text-xs rounded-[8px] w-fit max-w-full" style={chip}>
      <summary className="flex items-center gap-2 px-3 py-2 cursor-pointer select-none">
        {label}
        <ChevronRight className="w-3 h-3 shrink-0" style={{ color: "var(--text-muted)" }} aria-hidden />
        <span style={{ color: "var(--text-muted)" }}>Technical details</span>
      </summary>
      <div className="px-3 pb-2 space-y-1.5" style={{ color: "var(--text-secondary)" }}>
        <p>
          Tool: <span className="mono-tag break-all">{tc.name}</span>
        </p>
        {raw && (
          <pre
            className="p-2 rounded-[8px] overflow-auto max-h-64 whitespace-pre-wrap break-words"
            style={{ background: "var(--claw-surface)", border: "1px solid var(--claw-border)" }}
          >
            {raw}
          </pre>
        )}
      </div>
    </details>
  );
}

/** A reply's tool steps. A run of plain steps folds into one closed "Did N steps" line, so a long
 *  task is not a wall of identical chips; a step with a screenshot stays in view with its picture. */
function ToolSteps({ msg }: { msg: Message }) {
  const calls = msg.tool_calls ?? [];
  const shotFor = (i: number) => msg.screenshots?.find((s) => s.index === i);
  // Indexes into `calls`, in runs: each screenshot step alone, consecutive plain steps together.
  const runs: { shot: boolean; items: number[] }[] = [];
  calls.forEach((tc, i) => {
    const shot = shotFor(i) !== undefined || hasDroppedScreenshot(tc.result);
    const last = runs[runs.length - 1];
    if (!shot && last && !last.shot) last.items.push(i);
    else runs.push({ shot, items: [i] });
  });
  const badge = (i: number) => (
    <ToolCallBadge
      key={`${calls[i].tool_call_id ?? calls[i].name}-${i}`}
      tc={calls[i]}
      screenshot={shotFor(i)}
      turnImages={msg.screenshots}
    />
  );
  return (
    <div className="mt-2 space-y-1">
      {runs.map((run) =>
        run.items.length > 1 ? (
          <details key={`run-${run.items[0]}`} className="text-xs">
            <summary className="cursor-pointer select-none w-fit py-1" style={{ color: "var(--text-muted)" }}>
              Did {run.items.length} steps
            </summary>
            <div className="mt-1 space-y-1">{run.items.map(badge)}</div>
          </details>
        ) : (
          badge(run.items[0])
        ),
      )}
    </div>
  );
}

function BlockedActionBadge({ ba }: { ba: BlockedAction }) {
  // "I didn't send an email." plus the reason in plain words; the tool id
  // never shows. A server too old to send the phrase gets a plain stand-in.
  const phrase = typeof ba.phrase === "string" ? ba.phrase.trim() : "";
  const reason = typeof ba.reason === "string" ? ba.reason.trim() : "";
  return (
    <div
      className="text-xs flex items-start gap-2 px-3 py-2 rounded-[8px]"
      style={{
        background: "var(--fill-danger)",
        border: "1px solid var(--border-danger)",
      }}
    >
      <XCircle className="w-3.5 h-3.5 mt-px shrink-0" style={{ color: "var(--accent-danger)" }} aria-hidden />
      <span className="min-w-0 break-words" style={{ color: "var(--text-secondary)" }}>
        <span style={{ color: "var(--accent-danger)" }} className="font-medium">
          {phrase ? `I didn't ${phrase}.` : "I skipped a step."}
        </span>
        {reason && ` ${reason}`}
      </span>
    </div>
  );
}

// What an empty thread offers instead of a blank box: one tap sends it, and together they show
// the kinds of thing Crawler does (book, check classes, schedule, compare).
const EXAMPLE_TASKS = [
  "Find a highly rated Italian place near me and book a table for 2 tomorrow at 7",
  "What's due this week in my classes?",
  "Remind me every weekday at 8am to check my email",
  "Compare prices for AirPods Pro on Amazon and Best Buy",
];

function ExampleTasks({ disabled, onPick }: { disabled: boolean; onPick: (text: string) => void }) {
  return (
    <div className="flex flex-col items-center justify-center h-full gap-3 text-center">
      <p className="text-base font-medium" style={{ color: "var(--text-primary)" }}>
        Tell Crawler what you want done
      </p>
      <p className="text-sm" style={{ color: "var(--text-muted)" }}>
        Type below, or start with one of these:
      </p>
      <ul className="grid gap-2 sm:grid-cols-2 w-full max-w-2xl mt-1">
        {EXAMPLE_TASKS.map((task) => (
          <li key={task}>
            <button
              type="button"
              disabled={disabled}
              onClick={() => onPick(task)}
              className="w-full h-full text-left text-sm px-4 py-3 rounded-[10px] disabled:opacity-50"
              style={{
                minHeight: 44,
                background: "var(--claw-surface)",
                border: "1px solid var(--claw-border)",
                color: "var(--text-secondary)",
              }}
            >
              {task}
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** The switched-off capability a reply says is off. Matched on the first sentence of that
 *  capability's own when_denied line ("Browser control is turned off."), which is what the model
 *  is given to say and what a capability_off step carries as its reason. */
function offCapabilityIn(msg: Message, off: CapabilityStatus[]): CapabilityStatus | undefined {
  if (msg.role !== "assistant" || msg.error) return undefined;
  const text = [msg.content, ...(msg.blocked_actions ?? []).map((ba) => ba.reason)]
    .join(" ")
    .toLowerCase();
  return off.find((cap) => {
    const lead = (cap.when_denied ?? "").split(".")[0].trim().toLowerCase();
    return lead.length > 10 && text.includes(lead);
  });
}

/** Under that reply, the owner's way to turn the switch on there and then, and to resend the
 *  request. Its key, label and description come from the server's capability report, never from
 *  the reply, and the switch only flips after the owner confirms with the description in view. */
function TurnOnOffer({ cap, onRetry }: { cap: CapabilityStatus; onRetry: () => void }) {
  const [asking, setAsking] = useState(false);
  const [on, setOn] = useState(false);
  const button = {
    minHeight: 36,
    border: "1px solid var(--border-accent)",
    color: "var(--accent-primary)",
  };
  if (on) {
    return (
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <span role="status" className="text-xs" style={{ color: "var(--accent-success)" }}>
          {cap.label} is on.
        </span>
        <button type="button" onClick={onRetry} className="px-3 py-2 rounded-[8px] text-xs font-semibold" style={button}>
          Try again
        </button>
      </div>
    );
  }
  return (
    <>
      <button
        type="button"
        onClick={() => setAsking(true)}
        className="mt-2 px-3 py-2 rounded-[8px] text-xs font-semibold"
        style={button}
      >
        Turn on {cap.label}
      </button>
      <ConfirmDialog
        open={asking}
        title={`Turn on “${cap.label}”?`}
        message={cap.description}
        confirmLabel="Turn on"
        onCancel={() => setAsking(false)}
        onConfirm={async () => {
          await updateCapabilities({ [cap.key]: true });
          setAsking(false);
          setOn(true);
        }}
      />
    </>
  );
}

/** The name of the scheduled task (the heartbeat) whose own instructions this "user" message is,
 *  or null: services/automation/turns.py writes them as `Scheduled task "<name>", run for ...`. */
function scheduledRun(msg: Message): string | null {
  if (msg.role !== "user") return null;
  return /^Scheduled task "([^"\n]{1,80})", run for /.exec(msg.content ?? "")?.[1] ?? null;
}

/** A run Crawler started on its own: one quiet line, not a page of its instructions in the
 *  owner's bubble (nobody typed them). The instructions are one click away. */
function ScheduledRunLine({ msg }: { msg: Message }) {
  const at = msg.created_at
    ? new Date(msg.created_at).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })
    : "";
  return (
    <details className="text-xs" style={{ color: "var(--text-muted)" }}>
      <summary
        className="cursor-pointer select-none w-fit mx-auto px-3 py-1 rounded-full"
        style={{ background: "var(--claw-surface)", border: "1px solid var(--claw-border)" }}
      >
        {scheduledRun(msg)} ran on its own{at ? ` · ${at}` : ""}
      </summary>
      <p
        className="mt-2 p-3 rounded-[10px] whitespace-pre-wrap"
        style={{ background: "var(--claw-surface)", color: "var(--text-secondary)" }}
      >
        {msg.content}
      </p>
    </details>
  );
}

function ApprovalCard({
  approval,
  onDecide,
}: {
  approval: PendingApproval;
  onDecide: (...decision: ApprovalDecision) => Promise<void>;
}) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const remaining = useCountdown(approval.expires_at);
  // The server enforces the TTL, so a click after this point would 404 —
  // disable the buttons instead of letting the user walk into that.
  const expired = remaining !== null && remaining <= 0;

  const handle = async (...decision: ApprovalDecision) => {
    setPending(true);
    setError(null);
    try {
      await onDecide(...decision);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setPending(false);
    }
  };

  // The runtime's warning opens with "Check this before you approve:"; the
  // callout's own label says that, so the sentence after it is shown.
  const riskNote = (approval.risk_note ?? "").replace(/^Check this before you approve:\s*/i, "");

  // The card's face (services/notifications/cards.py card_face): what kind
  // of request it is, and the one thing to look at, large. An older server
  // sends none: the sentence is then the face.
  const face = approval.face && approval.face.value ? approval.face : null;
  const [showDetails, setShowDetails] = useState(false);
  // Rows the face already shows whole are not listed again, unless that
  // would leave no rows (the card then lists them all, as before).
  const rows = (approval.details ?? []).filter(
    (row) => !face || (row.value !== face.value && row.value !== face.sub),
  );
  const listed = face && rows.length > 0 ? { ...approval, details: rows } : approval;
  const until =
    approval.expires_at && !expired
      ? new Date(approval.expires_at).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })
      : "";
  // ponytail: the bar is the last 15 minutes (a chat card's whole life); a
  // longer card stays full until then. Needs the card's start time to do better.
  const left = remaining === null ? 0 : Math.min(100, Math.max(0, (remaining / 900) * 100));

  // The owner's own design (2026-12-18): what is asking and that it waits,
  // the one fact large, the warning, the time left, then one wide "Allow
  // once" over "Deny" and "Details".
  return (
    <div
      data-approval-card
      className="mt-2 overflow-hidden"
      style={{
        background: "var(--claw-panel)",
        border: "1px solid var(--claw-border)",
        borderRadius: 18,
        boxShadow: "var(--shadow-card)",
        opacity: expired ? 0.7 : 1,
      }}
    >
      <div className="px-4 pt-4">
        <div className="flex items-center gap-3">
          <span
            className="inline-flex items-center justify-center w-10 h-10 rounded-[12px] shrink-0"
            style={{ background: "var(--claw-surface)" }}
          >
            <ShieldCheck className="w-5 h-5" style={{ color: "var(--accent-primary)" }} aria-hidden />
          </span>
          <div className="min-w-0 flex-1">
            <div className="text-[15px] font-semibold leading-tight" style={{ color: "var(--text-primary)" }}>
              Permission request
            </div>
            {face?.category && (
              <div className="text-xs mt-0.5" style={{ color: "var(--text-muted)" }}>
                {face.category}
              </div>
            )}
          </div>
          <span
            className="text-[11px] font-medium px-2.5 py-1 rounded-full shrink-0"
            style={
              expired
                ? { background: "var(--claw-surface)", color: "var(--text-muted)" }
                : { background: "var(--fill-warning)", color: "var(--accent-warning)" }
            }
          >
            {expired ? "Expired" : "Pending"}
          </span>
        </div>
        <div className="my-3.5" style={{ borderTop: "1px solid var(--claw-border)" }} />
        {/* The card's one plain sentence, verb first ("Send an email to
            priya@acme.com from your Gmail"): never a tool id. With a face
            it stays on the card for a screen reader. */}
        {face ? (
          <div className="mb-3">
            <div
              className="text-[11px] font-medium uppercase"
              style={{ color: "var(--text-muted)", letterSpacing: "0.08em" }}
            >
              {face.label}
            </div>
            <p
              className="text-xl font-semibold leading-snug break-words mt-1"
              style={{ color: "var(--text-primary)" }}
            >
              {face.value}
            </p>
            {face.sub && (
              <p className="text-[13px] mt-1 break-words" style={{ color: "var(--text-secondary)" }}>
                {face.sub}
              </p>
            )}
            {face.value !== approval.reason && <p className="sr-only">{approval.reason}</p>}
          </div>
        ) : (
          <p
            className="text-base font-semibold leading-snug mb-3"
            style={{ color: "var(--text-primary)" }}
          >
            {approval.reason}
          </p>
        )}
        {/* A purchase is judged on what the page says (amount, merchant,
            items, screenshot), so its card shows those instead of the model's
            arguments. */}
        {approval.tool_name === PURCHASE_TOOL ? (
          <PurchaseApproval approval={approval} />
        ) : isSentenceCard(approval) ? (
          // A browser.act step is approved on the page it will run on: the
          // picture taken when the card was made, its target outlined in red.
          <ApprovalPicture approval={approval} alt={ACT_PICTURE_ALT} className="mb-3" />
        ) : (
          // Every value the face does not already show, labelled, whole (spec F3).
          <ApprovalDetailList approval={listed} className="mb-3" />
        )}
        {/* What the server's call checks noticed (security wave), on every card type. */}
        <SecurityNotes notes={approval.security_notes} />
        {/* Backend-flagged risk: the request was shaped by external/untrusted
            content. Directly above the buttons so it cannot be missed on the
            way to Allow once. */}
        {approval.risk_note && (
          <div
            className="flex items-start gap-2.5 px-3.5 py-3 rounded-[12px] mb-3"
            style={{ background: "var(--fill-warning)" }}
          >
            <AlertTriangle
              className="w-4 h-4 mt-0.5 shrink-0"
              style={{ color: "var(--accent-warning)" }}
              aria-hidden
            />
            <div className="min-w-0">
              <div className="text-[13px] font-semibold" style={{ color: "var(--accent-warning)" }}>
                Check this first
              </div>
              <p className="text-[13px] leading-snug mt-0.5 break-words" style={{ color: "var(--text-secondary)" }}>
                {riskNote ? riskNote.charAt(0).toUpperCase() + riskNote.slice(1) : approval.risk_note}
              </p>
            </div>
          </div>
        )}
        {error && (
          <p role="alert" className="text-xs mb-3" style={{ color: "var(--accent-danger)" }}>
            {error}
          </p>
        )}
        {expired ? (
          <ApprovalAsk remaining={remaining} className="mb-3" />
        ) : (
          remaining !== null && (
            <div className="mb-4">
              <div className="flex items-center justify-between gap-3 text-xs" style={{ color: "var(--text-muted)" }}>
                <span className="inline-flex items-center gap-1.5">
                  <Timer className="w-3.5 h-3.5" aria-hidden />
                  Expires in {expiresInWords(remaining)}
                </span>
                {until && <span>until {until}</span>}
              </div>
              <div
                className="mt-2 h-1 rounded-full overflow-hidden"
                style={{ background: "var(--claw-surface)" }}
                aria-hidden
              >
                <div
                  className="h-full rounded-full"
                  style={{ width: `${left}%`, background: "var(--accent-primary)", transition: "width 1s linear" }}
                />
              </div>
            </div>
          )
        )}
      </div>
      <div className="grid grid-cols-2 gap-2 px-4 pb-4">
        <button
          type="button"
          disabled={pending || expired}
          onClick={() => handle(true)}
          className="col-span-2 rounded-[12px] text-sm font-semibold disabled:opacity-50 inline-flex items-center justify-center gap-2 transition-[filter] hover:brightness-125"
          style={{ minHeight: 46, background: "var(--fill-success)", color: "var(--accent-success)" }}
        >
          {pending ? (
            <Loader2 className="w-4 h-4 animate-spin" aria-hidden />
          ) : (
            <CheckCircle2 className="w-4 h-4" aria-hidden />
          )}
          Allow once
        </button>
        <button
          type="button"
          disabled={pending || expired}
          onClick={() => handle(false)}
          className="rounded-[12px] text-sm font-medium disabled:opacity-50 inline-flex items-center justify-center gap-2 transition-colors hover:bg-[var(--claw-surface-active)]"
          style={{ minHeight: 42, background: "var(--claw-surface)", color: "var(--accent-danger)" }}
        >
          <X className="w-4 h-4" aria-hidden />
          Deny
        </button>
        <button
          type="button"
          aria-expanded={showDetails}
          onClick={() => setShowDetails((shown) => !shown)}
          className="rounded-[12px] text-sm font-medium inline-flex items-center justify-center gap-2 transition-colors hover:bg-[var(--claw-surface-active)]"
          style={{ minHeight: 42, background: "var(--claw-surface)", color: "var(--text-secondary)" }}
        >
          <FileText className="w-4 h-4" aria-hidden />
          Details
        </button>
      </div>
      <ApprovalMoreOptions
        approval={approval}
        showArguments={isDetailsCard(approval)}
        open={showDetails}
        onOpenChange={setShowDetails}
        className="px-4 pb-3"
      >
        <WeeklyAppButton
          approval={approval}
          disabled={pending || expired}
          onAllow={() => handle(true, "week")}
        />
        <HourlySiteButton
          approval={approval}
          disabled={pending || expired}
          onAllow={() => handle(true, "site")}
        />
        <LowRiskGrantButton
          approval={approval}
          disabled={pending || expired}
          onAllow={() => handle(true, "low_risk")}
        />
      </ApprovalMoreOptions>
    </div>
  );
}

/** The documents a user turn carried, as chips: name and what the server
 *  found ("12 pages"). Rendered from `Message.attachments` entries whose kind
 *  is "file", so a reloaded thread shows them too (top10:file_extraction). */
function FileChips({ attachments }: { attachments?: Message["attachments"] }) {
  const files = (attachments ?? []).filter(
    (a): a is FileAttachment => a?.kind === "file" && typeof (a as FileAttachment).name === "string",
  );
  if (files.length === 0) return null;
  return (
    <ul className="flex flex-wrap gap-2 mb-2" aria-label="Attached files">
      {files.map((file) => (
        <li
          key={file.file_id}
          className="inline-flex items-center gap-1.5 rounded-[8px] px-2 py-1 text-xs max-w-full"
          style={{
            border: "1px solid var(--claw-border)",
            color: "var(--text-secondary)",
            background: "var(--claw-panel)",
          }}
        >
          <FileText className="w-3.5 h-3.5 shrink-0" aria-hidden />
          <span className="truncate">{fileChipLabel(file)}</span>
        </li>
      ))}
    </ul>
  );
}

/** A turn that never reached the server, kept so Retry can resend it intact. */
interface FailedTurn {
  content: string;
  images: string[];
  /** Documents the turn carried (top10:file_extraction). */
  files?: FileAttachment[];
  error: string;
  /** The optimistic user bubble this attempt left behind, so a retry can
   *  replace exactly that one rather than every pending bubble. */
  userTempId: string;
}

/** First-run setup's chat (pages/setup/SetupChat.tsx): `ask` opens a fresh thread, every turn is
 *  marked `setup` for the server's setup prompt, and `renderReply` draws Crawler's replies (its
 *  proposed step cards). No conversation list. */
export interface ChatSetupMode {
  ask: string;
  renderReply: (content: string) => ReactNode;
}

export default function Chat({ setup }: { setup?: ChatSetupMode } = {}) {
  // The desktop app's Quick Ask panel (/chat?compact=1): a fresh thread per launch, the input
  // focused, and one-click next steps above it. Read from the URL, not the router, so the page
  // also renders on its own.
  const compact = new URLSearchParams(window.location.search).get("compact") === "1";
  const startedFresh = useRef(false);
  // A task another page handed over (services/chatAsk.ts), sent once on a new thread.
  const [ask] = useState(() => setup?.ask ?? pendingChatAsk());
  const askSent = useRef(false);
  const [me, setMe] = useState<User | null>(null);
  const [authError, setAuthError] = useState<string | null>(null);
  // The owner's switched-off capabilities, so a reply that says one is off can offer to turn it on.
  const [offCaps, setOffCaps] = useState<CapabilityStatus[]>([]);
  const [conversations, setConversations] = useState<Conversation[]>([]);
  // searchInput is what the user is typing; searchTerm is the debounced
  // value the query actually runs on.
  const [searchInput, setSearchInput] = useState("");
  const [searchTerm, setSearchTerm] = useState("");
  const [convRetryKey, setConvRetryKey] = useState(0);
  // A list failure belongs to the query that produced it, so a retry or a
  // new search starts without one — derived here rather than reset by the
  // fetch effect in an extra render.
  const convQuery = `${convRetryKey}\u0000${searchTerm}`;
  const [convFailure, setConvFailure] = useState<{ query: string; message: string } | null>(
    null,
  );
  const convError = convFailure?.query === convQuery ? convFailure.message : null;
  const [hasMoreConvs, setHasMoreConvs] = useState(false);
  const [loadingMoreConvs, setLoadingMoreConvs] = useState(false);
  // The list has answered once: until then an empty thread may only be the latest one on its way,
  // so the example tasks wait rather than flash.
  const [listLoaded, setListLoaded] = useState(false);
  const [activeConv, setActiveConv] = useState<string | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [messagesError, setMessagesError] = useState<string | null>(null);
  const [messagesRetryKey, setMessagesRetryKey] = useState(0);
  const [approvals, setApprovals] = useState<PendingApproval[]>([]);
  // The app the last decision allowed for a week, shown under the cards.
  const [weeklyAllowed, setWeeklyAllowed] = useState<WeeklyGrant | null>(null);
  // Whether that grant is a website's hour (the site button) rather than an app's week.
  const [allowedIsSite, setAllowedIsSite] = useState(false);
  // The account the last decision allowed low-risk changes on, likewise.
  const [lowRiskAllowed, setLowRiskAllowed] = useState<LowRiskGrant | null>(null);
  const [loadingMessages, setLoadingMessages] = useState(false);
  const [sending, setSending] = useState(false);
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);
  const [renamingId, setRenamingId] = useState<string | null>(null);
  const [renameText, setRenameText] = useState("");
  const [renameError, setRenameError] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<Conversation | null>(null);
  const [failedTurn, setFailedTurn] = useState<FailedTurn | null>(null);
  // Live status line while a turn streams ("Searching the web…"), in plain
  // words: never a tool id.
  const [streamStatus, setStreamStatus] = useState<string | null>(null);
  // Below the desktop breakpoint the conversation list is an overlay over
  // the thread rather than a column beside it.
  const [listOpen, setListOpen] = useState(false);
  const isDesktop = useMediaQuery(DESKTOP_QUERY, true);
  const listRef = useRef<HTMLDivElement>(null);
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  // Whether the reader is at the live end of the thread. Streaming only
  // scrolls while this is true, so scrolling up to re-read something is not
  // undone by the next token.
  const [atBottom, setAtBottom] = useState(true);
  // action_ids GET /agent/approvals has returned at least once. Lets the
  // poller drop cards decided elsewhere (absent from the server list) while
  // never clobbering stream-delivered approvals the server has not yet
  // exposed through the list endpoint.
  const serverSeenApprovals = useRef<Set<string>>(new Set());
  // action_ids this tab has already decided. The server drops them from the
  // list on the next fetch, but a poll that was already in flight when the
  // decision landed would otherwise resurrect a card the user just resolved
  // (and clicking it again 404s). Cleared per conversation with the rest.
  const decidedApprovals = useRef<Set<string>>(new Set());
  // Mirrors `activeConv` so an in-flight approvals fetch can tell it was
  // scoped to a conversation the user has since navigated away from, and
  // drop its result instead of clobbering the new thread's cards.
  const activeConvRef = useRef<string | null>(null);
  // Controller for the in-flight stream; lets the Stop button abort it.
  const abortRef = useRef<AbortController | null>(null);
  // The stream Stop was already pressed for, so a second press sends nothing.
  const stopSentFor = useRef<AbortController | null>(null);
  // A conversation sendContent just created for its own first turn. It is empty and that turn is
  // already streaming into it, so the thread loader must neither fetch it (blanking the bubbles)
  // nor abort the stream.
  const skipLoadFor = useRef<string | null>(null);

  const closeList = useCallback(() => setListOpen(false), []);
  useFocusTrap(listOpen && !isDesktop, listRef, closeList);

  // Load the current user once
  useEffect(() => {
    let cancelled = false;
    getMe()
      .then((u) => {
        if (!cancelled) setMe(u);
      })
      .catch((err: Error) => {
        if (!cancelled) setAuthError(err.message);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // Only the owner may flip a switch, so only the owner's page asks which are off.
  useEffect(() => {
    if (!me?.is_admin) return;
    let cancelled = false;
    getCapabilities()
      .then((caps) => {
        if (!cancelled) setOffCaps(caps.filter((c) => !c.enabled));
      })
      .catch(() => {
        /* no offer, the reply's own words still say where the switch is */
      });
    return () => {
      cancelled = true;
    };
  }, [me]);

  // Debounce the search box so typing does not fire a query per keystroke.
  useEffect(() => {
    const timer = setTimeout(() => setSearchTerm(searchInput), 250);
    return () => clearTimeout(timer);
  }, [searchInput]);

  // Load the first page of conversations when we know the user, and again
  // whenever the (debounced) search term changes.
  useEffect(() => {
    if (!me) return;
    let cancelled = false;
    getConversations({ limit: CONV_PAGE_SIZE, offset: 0, q: searchTerm })
      .then((convs) => {
        if (cancelled) return;
        setListLoaded(true);
        setConversations(convs);
        setHasMoreConvs(convs.length === CONV_PAGE_SIZE);
        if (compact && !startedFresh.current) {
          // Quick Ask starts on a new thread once per page load — once per app launch, as the
          // panel is hidden and shown, never reloaded. The latest thread if that fails.
          startedFresh.current = true;
          createConversation(DEFAULT_TITLE)
            .then((conv) => {
              setConversations((prev) => [conv, ...prev]);
              setActiveConv(conv.id);
            })
            .catch((err: Error) => {
              setCreateError(err.message);
              setActiveConv((current) => current ?? convs[0]?.id ?? null);
            });
        } else if (!searchTerm && convs.length > 0 && !ask) {
          // Only auto-select while browsing: during a search, jumping into
          // the first hit would yank the reader out of the thread they are
          // already reading.
          setActiveConv((current) => current ?? convs[0].id);
        }
      })
      .catch((err: Error) => {
        if (cancelled) return;
        setListLoaded(true);
        setConvFailure({ query: convQuery, message: err.message });
      });
    return () => {
      cancelled = true;
    };
    // convQuery already encodes convRetryKey; it is the Retry button's
    // only way of re-running this effect.
  }, [me, convQuery, searchTerm, compact, ask]);

  // Switching threads (or retrying a failed load) starts the thread UI from a
  // clean slate. This is adjusted during render — React's "reset state when
  // a prop changes" pattern — so the previous thread's cards and errors are
  // never committed under the new conversation; the effect below does only
  // the external work (abort the old stream, fetch the new thread).
  const [threadShown, setThreadShown] = useState({
    conv: activeConv,
    retry: messagesRetryKey,
  });
  if (threadShown.conv !== activeConv || threadShown.retry !== messagesRetryKey) {
    setThreadShown({ conv: activeConv, retry: messagesRetryKey });
    setFailedTurn(null);
    setAtBottom(true);
    setApprovals([]);
    setWeeklyAllowed(null);
    setMessagesError(null);
    if (activeConv) setLoadingMessages(true);
    else setMessages([]);
  }

  // Load messages (and any still-pending approvals) when the active
  // conversation changes. Approvals are persisted server-side, so fetching
  // them here means Approve/Deny cards survive page reloads instead of
  // living only in the transient send-message response.
  useEffect(() => {
    if (activeConv && activeConv === skipLoadFor.current) {
      skipLoadFor.current = null;
      serverSeenApprovals.current = new Set();
      decidedApprovals.current = new Set();
      return;
    }
    // A turn still streaming into the thread we are leaving would write its
    // tokens into the new one's state.
    abortRef.current?.abort();
    abortRef.current = null;
    if (!activeConv) return;
    let cancelled = false;
    serverSeenApprovals.current = new Set();
    decidedApprovals.current = new Set();
    Promise.all([
      getConversation(activeConv),
      // A failed approvals fetch should not block the thread itself.
      getPendingApprovals().catch(() => null),
    ])
      .then(([conv, pending]) => {
        if (cancelled) return;
        setMessages(conv.messages ?? []);
        if (pending) {
          for (const pa of pending) serverSeenApprovals.current.add(pa.action_id);
          setApprovals(
            pending.filter(
              (pa) => !pa.conversation_id || pa.conversation_id === activeConv,
            ),
          );
        }
      })
      .catch((err: Error) => {
        if (!cancelled) {
          setMessages([]);
          setMessagesError(err.message);
        }
      })
      .finally(() => {
        if (!cancelled) setLoadingMessages(false);
      });
    return () => {
      cancelled = true;
    };
  }, [activeConv, messagesRetryKey]);

  useEffect(() => {
    activeConvRef.current = activeConv;
  }, [activeConv]);

  // Leaving the page mid-turn should not leave a reader writing into state
  // that has been torn down.
  useEffect(() => () => abortRef.current?.abort(), []);

  // Pull the approvals queue for the open conversation. Merged by action_id:
  // the server row wins when both exist (it carries the real arguments,
  // reason, expires_at and risk_note — the SSE frame carries none of those),
  // and stream-delivered approvals the list endpoint has never returned are
  // kept. Only cards the server once listed and has since resolved (decided
  // elsewhere, expired and swept) or that this tab decided are dropped.
  // Reads the open thread from the ref, not this render: a first send creates its conversation
  // mid-turn, and its closing refresh must reach that thread's cards.
  const refreshApprovals = useCallback(async () => {
    const conv = activeConvRef.current;
    if (!conv) return;
    let pending: PendingApproval[];
    try {
      pending = await getPendingApprovals();
    } catch {
      return; // Best-effort; the next tick catches up.
    }
    // The user may have switched threads while this was in flight; the
    // scoping below would then be wrong for what is on screen.
    if (activeConvRef.current !== conv) return;
    const scoped = pending.filter(
      (pa) =>
        // Already resolved from this tab — never re-show it, even if this
        // response was in flight when the decision landed.
        !decidedApprovals.current.has(pa.action_id) &&
        (!pa.conversation_id || pa.conversation_id === conv),
    );
    for (const pa of pending) serverSeenApprovals.current.add(pa.action_id);
    setApprovals((prev) => {
      const fromServer = new Set(scoped.map((pa) => pa.action_id));
      const streamOnly = prev.filter(
        (pa) =>
          !fromServer.has(pa.action_id) &&
          !decidedApprovals.current.has(pa.action_id) &&
          !serverSeenApprovals.current.has(pa.action_id),
      );
      return [...scoped, ...streamOnly];
    });
  }, []);

  // Keep the queue live so an approval raised on another device/tab shows up
  // here without a reload, well inside the server-side TTL.
  useEffect(() => {
    if (!activeConv) return;
    const interval = setInterval(() => void refreshApprovals(), APPROVAL_POLL_MS);
    return () => clearInterval(interval);
  }, [activeConv, refreshApprovals]);

  const handleScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    setAtBottom(
      el.scrollHeight - el.scrollTop - el.clientHeight <= NEAR_BOTTOM_PX,
    );
  };

  const jumpToLatest = () => {
    setAtBottom(true);
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  };

  // Follow the conversation only while the reader is already at the end of
  // it. Scrolling up is an explicit "I am reading something else"; yanking
  // them back on every streamed token made scrollback unusable.
  useEffect(() => {
    if (!atBottom) return;
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages, approvals, atBottom]);

  const handleNewConversation = async () => {
    if (!me || creating) return;
    setCreating(true);
    setCreateError(null);
    try {
      const conv = await createConversation(DEFAULT_TITLE);
      setConversations((prev) => [conv, ...prev]);
      setActiveConv(conv.id);
      setMessages([]);
      setListOpen(false);
    } catch (err) {
      setCreateError((err as Error).message);
    } finally {
      setCreating(false);
    }
  };

  const handleLoadMoreConversations = async () => {
    if (loadingMoreConvs) return;
    setLoadingMoreConvs(true);
    try {
      const next = await getConversations({
        limit: CONV_PAGE_SIZE,
        offset: conversations.length,
        q: searchTerm,
      });
      setConversations((prev) => {
        const seen = new Set(prev.map((c) => c.id));
        return [...prev, ...next.filter((c) => !seen.has(c.id))];
      });
      setHasMoreConvs(next.length === CONV_PAGE_SIZE);
    } catch (err) {
      setConvFailure({ query: convQuery, message: (err as Error).message });
    } finally {
      setLoadingMoreConvs(false);
    }
  };

  const startRename = (conv: Conversation) => {
    setRenamingId(conv.id);
    setRenameText(conv.title || "");
    setRenameError(null);
  };

  const cancelRename = () => {
    setRenamingId(null);
    setRenameError(null);
  };

  const commitRename = async () => {
    if (!renamingId) return;
    const title = renameText.trim();
    const current = conversations.find((c) => c.id === renamingId);
    if (!title || !current || title === current.title) {
      cancelRename();
      return;
    }
    try {
      const updated = await updateConversation(renamingId, { title });
      setConversations((prev) =>
        prev.map((c) => (c.id === updated.id ? updated : c)),
      );
      cancelRename();
    } catch (err) {
      setRenameError((err as Error).message);
    }
  };

  const handleDeleteConversation = async () => {
    if (!deleteTarget) return;
    await deleteConversation(deleteTarget.id);
    const deletedId = deleteTarget.id;
    const remaining = conversations.filter((c) => c.id !== deletedId);
    setConversations(remaining);
    if (activeConv === deletedId) {
      setActiveConv(remaining[0]?.id ?? null);
    }
    setDeleteTarget(null);
  };

  // After the first user message, give the conversation a real title so the
  // sidebar is not a wall of identical "New Conversation" rows. Cosmetic —
  // failures are ignored and the default title simply stays.
  const maybeAutoTitle = (conv: Conversation | undefined, content: string) => {
    if (!conv || conv.title !== DEFAULT_TITLE) return;
    const compact = content.replace(/\s+/g, " ").trim();
    if (!compact) return;
    const title =
      compact.length > AUTO_TITLE_MAX
        ? `${compact.slice(0, AUTO_TITLE_MAX).trimEnd()}…`
        : compact;
    updateConversation(conv.id, { title })
      .then((updated) => {
        setConversations((prev) =>
          prev.map((c) => (c.id === updated.id ? updated : c)),
        );
      })
      .catch(() => {
        /* keep the default title on failure */
      });
  };

  const handleRetry = async (
    errorMessageId: string,
    content: string,
    images: string[],
    files: FileAttachment[] = [],
  ) => {
    if (sending) return;
    // Drop the error bubble; the resend renders its own fresh pair.
    setMessages((prev) => prev.filter((m) => m.id !== errorMessageId));
    await sendContent(content, images, files);
  };

  const handleStop = () => {
    const controller = abortRef.current;
    if (!controller || stopSentFor.current === controller) return;
    stopSentFor.current = controller;
    // Ask the server to stop the task. It ends at its next step (a started
    // tool call is never cut short) with a short "Stopped." reply that
    // arrives on this stream, `done` included, and is saved like any other,
    // so the stream stays open for it. It is cut here only if the request
    // fails or the turn has not ended within STOP_FALLBACK_MS; the server
    // then finishes the turn on its own and saves it (on_orphaned).
    setStreamStatus("Stopping…");
    const cut = () => {
      if (abortRef.current === controller) controller.abort();
    };
    setTimeout(cut, STOP_FALLBACK_MS);
    stopAgent().catch(cut);
  };

  const sendContent = async (
    content: string,
    images: string[],
    files: FileAttachment[] = [],
  ) => {
    if (!me || sending) return;
    if (!content && images.length === 0 && files.length === 0) return;
    // No thread open yet: the box is never a dead end, so this turn opens one itself (below).
    let conv = activeConv ?? "";
    let created: Conversation | null = null;

    // Optimistically render the user message + an empty assistant bubble
    // that fills in as content_delta events arrive.
    const userTempId = nextTempId("user");
    const asstTempId = nextTempId("asst");
    const optimisticUser: Message = {
      id: userTempId,
      conversation_id: conv,
      role: "user",
      content,
      images,
      ...(files.length > 0 ? { attachments: files } : {}),
      created_at: new Date().toISOString(),
    };
    const streamingAssistant: Message = {
      id: asstTempId,
      conversation_id: conv,
      role: "assistant",
      content: "",
      tool_calls: [],
      blocked_actions: [],
      created_at: new Date().toISOString(),
    };
    setMessages((prev) => [...prev, optimisticUser, streamingAssistant]);
    setFailedTurn(null);
    setWeeklyAllowed(null);
    setSending(true);
    setStreamStatus(null);
    // A message the reader just sent is theirs to follow, wherever they had
    // scrolled to before.
    setAtBottom(true);

    const controller = new AbortController();
    abortRef.current = controller;

    const patchAssistant = (patch: Partial<Message>) =>
      setMessages((prev) =>
        prev.map((m) => (m.id === asstTempId ? { ...m, ...patch } : m)),
      );

    // A provider failure arrives as an `error` frame immediately followed
    // by an empty `done` frame; without this flag the done handler would
    // overwrite the error text with blank content.
    let errored = false;

    try {
      if (!conv) {
        // The same call as New Chat. The thread is marked as already shown, so switching to it
        // keeps these bubbles and this stream rather than loading it from the server.
        created = await createConversation(DEFAULT_TITLE);
        const fresh = created;
        conv = fresh.id;
        skipLoadFor.current = conv;
        setConversations((prev) => [fresh, ...prev]);
        setThreadShown({ conv, retry: messagesRetryKey });
        setActiveConv(conv);
      }
      await streamMessage(
        conv,
        content,
        {
          onUserMessage: (saved) =>
            setMessages((prev) =>
              // Keep the local attachments: the saved row may not echo them
              // back, and dropping them would blank thumbnails the user can
              // still see in their own message.
              prev.map((m) =>
                m.id === userTempId
                  ? {
                      ...saved,
                      images: saved.images ?? images,
                      attachments: saved.attachments ?? (files.length > 0 ? files : undefined),
                    }
                  : m,
              ),
            ),
          // The server sends each step's progress line ("Checking your
          // Canvas courses…", the one the chat channels show); a step without
          // one, or an older server, gets the plain stand-in.
          onToolCall: (_name, phrase) => setStreamStatus(phrase || WORKING_STATUS),
          onToolResult: () => setStreamStatus(WORKING_STATUS),
          onTeamPlan: (plan) =>
            patchAssistant({
              team: {
                task_id: plan.task_id,
                status: "running",
                subtasks: plan.subtasks.map((t) => ({ ...t, status: "waiting" as const })),
              },
            }),
          onTeamSubtask: (u) =>
            setMessages((prev) =>
              prev.map((m) =>
                m.id === asstTempId && m.team
                  ? {
                      ...m,
                      team: {
                        ...m.team,
                        subtasks: m.team.subtasks.map((t) =>
                          t.id === u.id
                            ? {
                                ...t,
                                status: u.status,
                                ...(u.model ? { model: u.model } : {}),
                                ...(u.attempt ? { attempts: u.attempt } : {}),
                              }
                            : t,
                        ),
                      },
                    }
                  : m,
              ),
            ),
          onTeamDone: (team) => patchAssistant({ team }),
          onContentDelta: (text) => {
            setStreamStatus(null);
            setMessages((prev) =>
              prev.map((m) =>
                m.id === asstTempId ? { ...m, content: m.content + text } : m,
              ),
            );
          },
          onPendingApproval: (approval) => {
            // The runtime emits the full PendingApprovalOut shape, so this is
            // normally a straight passthrough. The fallbacks stay because a
            // card with no sentence and no values, showing none of what is
            // being approved, is worse than a generic one; refreshApprovals()
            // below reconciles against the list endpoint either way.
            const raw = approval as PendingApproval & { tool?: string };
            const normalized: PendingApproval = {
              ...raw,
              tool_name: raw.tool_name ?? raw.tool ?? "unknown",
              arguments: raw.arguments ?? {},
              reason: raw.reason ?? "Crawler needs your OK before the next step.",
              conversation_id: raw.conversation_id ?? conv,
            };
            setApprovals((prev) => {
              const seen = new Set(prev.map((pa) => pa.action_id));
              return seen.has(normalized.action_id) ? prev : [...prev, normalized];
            });
          },
          onBlocked: (blocked) =>
            // Append to the message's *current* blocked_actions via a
            // functional update. Reading `streamingAssistant` here would use
            // the array captured before streaming began (always []), so a
            // second blocked event in one turn would overwrite the first.
            setMessages((prev) =>
              prev.map((m) =>
                m.id === asstTempId
                  ? {
                      ...m,
                      blocked_actions: [...(m.blocked_actions ?? []), blocked],
                    }
                  : m,
              ),
            ),
          onDone: (data) => {
            if (errored) return;
            patchAssistant({
              content: data.content ?? "",
              tool_calls: data.tool_calls ?? [],
              blocked_actions: data.blocked_actions ?? [],
              screenshots: data.images ?? [],
              ...(data.team ? { team: data.team } : {}),
            });
          },
          onSaved: (saved) => {
            if (saved) {
              // Swap the temp assistant bubble for the persisted row, keeping
              // the streamed tool_calls/blocked metadata and the screenshots
              // (never saved, so only this bubble has them).
              setMessages((prev) =>
                prev.map((m) =>
                  m.id === asstTempId
                    ? {
                        ...saved,
                        tool_calls: m.tool_calls,
                        blocked_actions: m.blocked_actions,
                        screenshots: m.screenshots,
                        team: saved.team ?? m.team,
                      }
                    : m,
                ),
              );
            }
          },
          onError: (reason, info) => {
            errored = true;
            patchAssistant({
              content: reason,
              error: true,
              provider_error: info,
              retry_content: content,
              retry_images: images,
              retry_files: files,
            });
          },
        },
        controller.signal,
        images.length > 0 ? images : undefined,
        files.length > 0 ? files.map((f) => f.file_id) : undefined,
        !!setup,
      );
      maybeAutoTitle(created ?? conversations.find((c) => c.id === conv), content);
      // Any approval raised during this turn arrived over SSE with only
      // {tool, action_id, expires_at, risk_note}. Pull the full rows now so
      // the card shows the actual arguments immediately, rather than after
      // up to APPROVAL_POLL_MS.
      void refreshApprovals();
    } catch (err) {
      if (controller.signal.aborted) {
        // Stop cut the stream (its request failed, or the turn did not end
        // in time). The server finishes the turn on its own and
        // persists it, so whatever streamed so far is real output and stays,
        // marked as cut short; an assistant bubble that never got a token is
        // just noise.
        setMessages((prev) =>
          prev
            .map((m) =>
              m.id === asstTempId
                ? m.content
                  ? { ...m, content: `${m.content}\n\n*(stopped)*` }
                  : null
                : m,
            )
            .filter((m): m is Message => m !== null),
        );
      } else {
        // The whole request failed (auth, network, a server that refuses the
        // attachments). Drop the empty streaming bubble, keep the user's
        // message on screen, and hold the turn so Retry can resend it.
        setMessages((prev) => prev.filter((m) => m.id !== asstTempId));
        setFailedTurn({
          content,
          images,
          files,
          userTempId,
          error: (err as Error).message,
        });
      }
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      setSending(false);
      setStreamStatus(null);
    }
  };

  // The handed-over task goes out once the user and the thread list are known; with no thread
  // picked, sendContent opens a new one for it.
  const sendAsk = useEffectEvent((text: string) => void sendContent(text, []));
  useEffect(() => {
    if (!ask || !me || !listLoaded || askSent.current) return;
    askSent.current = true;
    forgetChatAsk();
    sendAsk(ask);
  }, [ask, me, listLoaded]);

  const handleApprovalDecision = async (actionId: string, ...decision: ApprovalDecision) => {
    const decided = await decideApproval(actionId, ...decision);
    // Record before removing: a poll that was already in flight must not
    // put this card back on screen.
    decidedApprovals.current.add(actionId);
    setApprovals((prev) => prev.filter((pa) => pa.action_id !== actionId));
    setWeeklyAllowed(decided.weekly ?? decided.site ?? null);
    setAllowedIsSite(!decided.weekly && Boolean(decided.site));
    setLowRiskAllowed(decided.low_risk ?? null);
    // The backend persists an assistant message with the tool outcome —
    // refetch the thread so the result of the decision is visible.
    if (activeConv) {
      try {
        const conv = await getConversation(activeConv);
        // Screenshots are never saved: carry the ones on screen over to
        // their saved rows (same ids since onSaved), or they would vanish.
        // The approved call's own pictures (a checkout's confirmation page)
        // arrive once, with the decision, and belong under its row.
        setMessages((prev) => {
          const shots = new Map(prev.map((m) => [m.id, m.screenshots]));
          if (decided.message_id && decided.images?.length) {
            shots.set(decided.message_id, decided.images);
          }
          return (conv.messages ?? []).map((m) => {
            const screenshots = shots.get(m.id);
            return screenshots ? { ...m, screenshots } : m;
          });
        });
      } catch {
        // The decision itself succeeded; the thread catches up on next load.
      }
    }
  };

  if (authError) {
    return (
      <div className="flex items-center justify-center chat-shell">
        <p role="alert" className="text-sm" style={{ color: "var(--accent-danger)" }}>
          {authError}
        </p>
      </div>
    );
  }

  const activeTitle =
    conversations.find((c) => c.id === activeConv)?.title || "Conversation";

  // Only the thread's last reply offers to turn a switch on: Try again resends the request
  // just before it.
  const lastMsg = messages[messages.length - 1];
  const offer = lastMsg && !sending ? offCapabilityIn(lastMsg, offCaps) : undefined;
  const retryAfterTurnOn = (key: string) => {
    const asked = [...messages].reverse().find((m) => m.role === "user");
    setOffCaps((prev) => prev.filter((c) => c.key !== key));
    if (asked) void sendContent(asked.content, asked.images ?? []);
  };

  return (
    <div
      className="relative flex chat-shell rounded-[14px] overflow-hidden"
      style={{
        background: "var(--claw-panel)",
        border: "1px solid var(--claw-border)",
        boxShadow: "var(--shadow-card)",
      }}
    >
      {/* Conversation List — a column beside the thread on a desktop, an
          overlay over it on anything narrower. */}
      {listOpen && !isDesktop && (
        <div
          className="absolute inset-0 z-20 lg:hidden"
          style={{ background: "var(--scrim)" }}
          onClick={closeList}
          aria-hidden
        />
      )}
      <div
        ref={listRef}
        id="conversation-list"
        role={listOpen && !isDesktop ? "dialog" : undefined}
        aria-modal={listOpen && !isDesktop ? true : undefined}
        aria-label="Conversations"
        className={clsx(
          setup
            ? "hidden"
            : [
                "absolute inset-y-0 left-0 z-30 w-[86%] max-w-[300px] flex flex-col shrink-0 transition-transform",
                "lg:static lg:w-72 lg:max-w-none lg:translate-x-0 lg:visible lg:z-auto",
                listOpen ? "translate-x-0 visible" : "-translate-x-full invisible",
              ],
        )}
        style={{
          borderRight: "1px solid var(--claw-border)",
          background: "var(--claw-sidebar)",
        }}
      >
        <div
          className="p-4 flex items-center gap-2"
          style={{ borderBottom: "1px solid var(--claw-border)" }}
        >
          <button
            type="button"
            onClick={handleNewConversation}
            disabled={!me || creating}
            className="flex-1 flex items-center justify-center gap-2 rounded-[10px] text-sm font-semibold disabled:opacity-50"
            style={{
              minHeight: 44,
              background: "var(--accent-primary)",
              color: "var(--text-on-accent)",
            }}
          >
            {creating ? <Loader2 className="w-4 h-4 animate-spin" /> : <Plus className="w-4 h-4" />}
            New Chat
          </button>
          <button
            type="button"
            onClick={closeList}
            aria-label="Close conversations"
            className="lg:hidden inline-flex items-center justify-center rounded-[10px] shrink-0"
            style={{ width: 44, height: 44, color: "var(--text-muted)" }}
          >
            <X className="w-4 h-4" aria-hidden />
          </button>
        </div>
        {createError && (
          <p role="alert" className="text-xs px-4 pt-2" style={{ color: "var(--accent-danger)" }}>
            Could not create a conversation: {createError}
          </p>
        )}
        <div className="px-4 pt-3 pb-2">
          <div className="eyebrow mb-2">Conversations</div>
          <div
            className="flex items-center gap-2 rounded-[8px] px-2.5"
            style={{
              minHeight: 40,
              background: "var(--bg-input)",
              border: "1px solid var(--claw-border)",
            }}
          >
            <Search
              className="w-3.5 h-3.5 shrink-0"
              style={{ color: "var(--text-muted)" }}
              aria-hidden
            />
            <input
              type="text"
              value={searchInput}
              onChange={(e) => setSearchInput(e.target.value)}
              placeholder="Search titles and messages"
              aria-label="Search conversations"
              className="flex-1 min-w-0 bg-transparent outline-none text-xs"
              style={{ color: "var(--text-primary)" }}
            />
            {searchInput && (
              <button
                type="button"
                onClick={() => setSearchInput("")}
                aria-label="Clear search"
                className="tap-target shrink-0"
                style={{ color: "var(--text-muted)" }}
              >
                <X className="w-3.5 h-3.5" aria-hidden />
              </button>
            )}
          </div>
        </div>
        <div className="flex-1 overflow-y-auto">
          {convError && (
            <div
              role="alert"
              className="mx-3 my-2 px-3 py-2.5 rounded-[8px]"
              style={{
                background: "var(--fill-danger)",
                border: "1px solid var(--border-danger)",
              }}
            >
              <p className="text-xs mb-2" style={{ color: "var(--accent-danger)" }}>
                Conversations failed to load: {convError}
              </p>
              <button
                type="button"
                onClick={() => setConvRetryKey((k) => k + 1)}
                className="inline-flex items-center gap-1.5 text-xs font-semibold"
                style={{ color: "var(--accent-danger)" }}
              >
                <RefreshCw className="w-3 h-3" aria-hidden />
                Retry
              </button>
            </div>
          )}
          {!convError && conversations.length === 0 && (
            <p
              className="text-xs text-center px-4 py-8"
              style={{ color: "var(--text-muted)" }}
            >
              {searchTerm
                ? `No conversations match “${searchTerm}”.`
                : "No conversations yet."}
            </p>
          )}
          {conversations.map((conv) => {
            const isActive = activeConv === conv.id;
            const isRenaming = renamingId === conv.id;
            return (
              <div
                key={conv.id}
                role="button"
                tabIndex={0}
                aria-current={isActive ? "true" : undefined}
                onClick={() => {
                  if (!isRenaming) {
                    setActiveConv(conv.id);
                    setListOpen(false);
                  }
                }}
                onKeyDown={(e) => {
                  if (!isRenaming && (e.key === "Enter" || e.key === " ")) {
                    e.preventDefault();
                    setActiveConv(conv.id);
                    setListOpen(false);
                  }
                }}
                className="group w-full text-left px-4 py-3 transition-colors relative cursor-pointer"
                style={{
                  minHeight: 56,
                  borderBottom: "1px solid var(--border-subtle)",
                  background: isActive ? "var(--claw-surface-active)" : "transparent",
                  boxShadow: isActive
                    ? "inset 2px 0 0 var(--accent-primary)"
                    : "none",
                }}
              >
                {isRenaming ? (
                  <div onClick={(e) => e.stopPropagation()}>
                    <input
                      type="text"
                      value={renameText}
                      autoFocus
                      aria-label="Conversation title"
                      onChange={(e) => setRenameText(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") void commitRename();
                        if (e.key === "Escape") cancelRename();
                      }}
                      onBlur={() => void commitRename()}
                      className="w-full px-2 py-1 rounded-[6px] text-sm outline-none"
                      style={{
                        background: "var(--bg-input)",
                        border: "1px solid var(--accent-primary)",
                        color: "var(--text-primary)",
                      }}
                    />
                    {renameError && (
                      <p role="alert" className="text-xs mt-1" style={{ color: "var(--accent-danger)" }}>
                        {renameError}
                      </p>
                    )}
                  </div>
                ) : (
                  <div className="flex items-center justify-between gap-2">
                    <span
                      className="text-sm font-medium truncate"
                      style={{ color: isActive ? "var(--text-primary)" : "var(--text-secondary)" }}
                    >
                      {conv.title || "Untitled"}
                    </span>
                    <span
                      className="mono-tag shrink-0 hidden sm:block"
                      style={{ color: "var(--text-muted)" }}
                    >
                      {formatRelative(conv.updated_at)}
                    </span>
                    <span className="row-actions flex items-center gap-1 shrink-0">
                      <button
                        type="button"
                        aria-label={`Rename ${conv.title || "Untitled"}`}
                        onClick={(e) => {
                          e.stopPropagation();
                          startRename(conv);
                        }}
                        className="tap-target p-1 rounded-[6px]"
                        style={{ color: "var(--text-muted)" }}
                      >
                        <Pencil className="w-3.5 h-3.5" aria-hidden />
                      </button>
                      <button
                        type="button"
                        aria-label={`Delete ${conv.title || "Untitled"}`}
                        onClick={(e) => {
                          e.stopPropagation();
                          setDeleteTarget(conv);
                        }}
                        className="tap-target p-1 rounded-[6px]"
                        style={{ color: "var(--accent-danger)" }}
                      >
                        <Trash2 className="w-3.5 h-3.5" aria-hidden />
                      </button>
                    </span>
                  </div>
                )}
              </div>
            );
          })}
          {!convError && hasMoreConvs && (
            <div className="px-4 py-3">
              <button
                type="button"
                onClick={() => void handleLoadMoreConversations()}
                disabled={loadingMoreConvs}
                className="w-full inline-flex items-center justify-center gap-2 rounded-[8px] text-xs font-medium disabled:opacity-50"
                style={{
                  minHeight: 44,
                  background: "var(--bg-input)",
                  border: "1px solid var(--claw-border)",
                  color: "var(--text-secondary)",
                }}
              >
                {loadingMoreConvs ? (
                  <Loader2 className="w-3.5 h-3.5 animate-spin" aria-hidden />
                ) : null}
                {loadingMoreConvs ? "Loading..." : "Load more"}
              </button>
            </div>
          )}
        </div>
      </div>

      {/* Chat Area */}
      <div className="flex-1 flex flex-col min-w-0">
        {/* The list is off-canvas below 1024px, so the thread carries its own
            way back to it there. The header itself stays at every width: it
            names the open thread. Token usage lives in Settings and Activity. */}
        <div
          className="flex items-center gap-2 px-3 py-2 lg:px-4 min-h-[56px]"
          style={{ borderBottom: "1px solid var(--claw-border)" }}
        >
          <button
            type="button"
            onClick={() => setListOpen(true)}
            aria-label="Show conversations"
            aria-expanded={listOpen}
            aria-controls="conversation-list"
            className={clsx(setup ? "hidden" : "lg:hidden inline-flex items-center justify-center rounded-[8px] shrink-0")}
            style={{ width: 40, height: 40, color: "var(--text-secondary)" }}
          >
            <PanelLeft className="w-4 h-4" aria-hidden />
          </button>
          <span
            className="text-sm font-medium truncate flex-1 min-w-0"
            style={{ color: "var(--text-primary)" }}
          >
            {activeConv ? activeTitle : "New chat"}
          </span>
        </div>

        {/* Messages */}
        <div
          ref={scrollRef}
          onScroll={handleScroll}
          className="flex-1 overflow-y-auto p-3 sm:p-4 space-y-4"
        >
          {/* Quick Ask has its own next-step chips above the input instead. */}
          {!compact &&
            !setup &&
            !loadingMessages &&
            !messagesError &&
            messages.length === 0 &&
            approvals.length === 0 &&
            (activeConv || listLoaded) && (
              <ExampleTasks
                disabled={!me || sending}
                onPick={(text) => void sendContent(text, [])}
              />
            )}
          {loadingMessages && (
            <div
              role="status"
              className="flex items-center justify-center h-full gap-2"
              style={{ color: "var(--text-muted)" }}
            >
              <Loader2 className="w-4 h-4 animate-spin" aria-hidden />
              <span className="text-sm">Loading messages...</span>
            </div>
          )}
          {!loadingMessages && activeConv && messagesError && (
            <div className="flex items-center justify-center h-full">
              <div
                role="alert"
                className="flex flex-col items-center gap-3 px-6 py-5 rounded-[12px]"
                style={{
                  background: "var(--fill-danger)",
                  border: "1px solid var(--border-danger)",
                }}
              >
                <div className="flex items-center gap-2">
                  <AlertTriangle className="w-4 h-4" style={{ color: "var(--accent-danger)" }} aria-hidden />
                  <p className="text-sm" style={{ color: "var(--accent-danger)" }}>
                    This conversation failed to load: {messagesError}
                  </p>
                </div>
                <button
                  type="button"
                  onClick={() => setMessagesRetryKey((k) => k + 1)}
                  className="inline-flex items-center gap-1.5 px-3 py-2 rounded-[8px] text-xs font-semibold"
                  style={{
                    minHeight: 36,
                    border: "1px solid var(--border-danger)",
                    color: "var(--accent-danger)",
                  }}
                >
                  <RefreshCw className="w-3 h-3" aria-hidden />
                  Retry
                </button>
              </div>
            </div>
          )}
          {!messagesError && messages.map((msg) => scheduledRun(msg) ? (
            <ScheduledRunLine key={msg.id} msg={msg} />
          ) : (
            <div
              key={msg.id}
              className={clsx("flex gap-3", msg.role === "user" ? "justify-end" : "")}
            >
              {msg.role === "assistant" && (
                <div
                  aria-hidden
                  className="w-8 h-8 rounded-[8px] flex items-center justify-center shrink-0"
                  style={{
                    background: "var(--accent-glow)",
                    border: "1px solid var(--border-accent)",
                  }}
                >
                  <Bot className="w-4 h-4" style={{ color: "var(--accent-primary)" }} />
                </div>
              )}
              <div
                className="max-w-[85%] sm:max-w-[70%] rounded-[12px] px-4 py-3"
                style={{
                  background:
                    msg.role === "user"
                      ? "var(--accent-primary)"
                      : msg.error || msg.role === "system"
                      ? "var(--fill-danger)"
                      : "var(--claw-surface)",
                  border:
                    msg.error || msg.role === "system"
                      ? "1px solid var(--border-danger)"
                      : msg.role === "assistant"
                      ? "1px solid var(--claw-border)"
                      : "none",
                }}
              >
                {msg.images && msg.images.length > 0 && (
                  <ul className="flex flex-wrap gap-2 mb-2">
                    {msg.images.map((src, i) => (
                      <li key={i}>
                        {/* Attachments the user picked themselves, so unlike
                            markdown images in assistant output there is no
                            third party whose URL could be fetched here. */}
                        <img
                          src={src}
                          alt={`Attachment ${i + 1}`}
                          className="w-20 h-20 rounded-[8px] object-cover"
                          style={{ border: "1px solid var(--claw-border)" }}
                        />
                      </li>
                    ))}
                  </ul>
                )}
                <FileChips attachments={msg.attachments} />
                {msg.error ? (
                  <div>
                    <p
                      role="alert"
                      className="text-sm whitespace-pre-wrap"
                      style={{ color: "var(--accent-danger)" }}
                    >
                      <ProviderErrorText
                        text={msg.content || "Something went wrong and I couldn't finish my reply. Try again."}
                        info={msg.provider_error}
                      />
                    </p>
                    {Boolean(
                      msg.retry_content || msg.retry_images?.length || msg.retry_files?.length,
                    ) && (
                      <button
                        type="button"
                        onClick={() =>
                          void handleRetry(
                            msg.id,
                            msg.retry_content ?? "",
                            msg.retry_images ?? [],
                            msg.retry_files ?? [],
                          )
                        }
                        disabled={sending}
                        className="mt-2 inline-flex items-center gap-1.5 text-xs font-semibold disabled:opacity-50"
                        style={{ color: "var(--accent-danger)" }}
                      >
                        <RefreshCw className="w-3 h-3" aria-hidden />
                        Retry
                      </button>
                    )}
                  </div>
                ) : msg.role === "assistant" ? (
                  // Assistant output may be shaped by untrusted tool data, so
                  // it renders through the exfiltration-safe markdown component
                  // (no auto-fetched images, no raw HTML, inert links).
                  <>
                    {msg.team && <TeamCard team={msg.team} />}
                    {setup ? setup.renderReply(msg.content) : <MarkdownMessage content={msg.content} />}
                  </>
                ) : (
                  msg.content && (
                    <p
                      className="text-sm whitespace-pre-wrap"
                      style={{
                        color:
                          msg.role === "user"
                            ? "var(--text-on-accent)"
                            : "var(--text-primary)",
                      }}
                    >
                      {msg.content}
                    </p>
                  )
                )}
                {msg.tool_calls && msg.tool_calls.length > 0 && <ToolSteps msg={msg} />}
                {msg.blocked_actions && msg.blocked_actions.length > 0 && (
                  <div className="mt-2 space-y-1">
                    {msg.blocked_actions.map((ba, i) => (
                      <BlockedActionBadge key={`${ba.tool_name}-${i}`} ba={ba} />
                    ))}
                  </div>
                )}
                {offer && msg === lastMsg && (
                  <TurnOnOffer key={offer.key} cap={offer} onRetry={() => retryAfterTurnOn(offer.key)} />
                )}
                <MessageTime iso={msg.created_at} onAccent={msg.role === "user"} />
              </div>
              {msg.role === "user" && (
                <div
                  aria-hidden
                  className="w-8 h-8 rounded-[8px] flex items-center justify-center shrink-0"
                  style={{
                    background: "var(--accent-glow)",
                    border: "1px solid var(--border-accent)",
                  }}
                >
                  <UserIcon className="w-4 h-4" style={{ color: "var(--accent-primary)" }} />
                </div>
              )}
            </div>
          ))}
          {/* Pending approvals for this conversation — sourced from the
              server so they survive reloads, plus any raised this turn. */}
          {!loadingMessages && !messagesError && approvals.length > 0 && (
            <div className="flex gap-3">
              <div
                aria-hidden
                className="w-8 h-8 rounded-[8px] flex items-center justify-center shrink-0"
                style={{
                  background: "var(--accent-glow)",
                  border: "1px solid var(--border-accent)",
                }}
              >
                <Shield className="w-4 h-4" style={{ color: "var(--accent-warning)" }} />
              </div>
              <div className="flex-1 min-w-0 space-y-2">
                {approvals.map((pa) => (
                  <ApprovalCard
                    key={pa.action_id}
                    approval={pa}
                    onDecide={(...decision) => handleApprovalDecision(pa.action_id, ...decision)}
                  />
                ))}
              </div>
            </div>
          )}
          {weeklyAllowed && (
            <WeeklyAllowedNote weekly={weeklyAllowed} site={allowedIsSite} className="ml-11" />
          )}
          {lowRiskAllowed && <LowRiskAllowedNote grant={lowRiskAllowed} className="ml-11" />}
          {/* A turn that never reached the server. The user's message is
              still on screen above; this offers it back rather than making
              them retype it (or re-pick the images). */}
          {failedTurn && (
            <div
              role="alert"
              className="flex flex-wrap items-center gap-3 px-4 py-3 rounded-[12px]"
              style={{
                background: "var(--fill-danger)",
                border: "1px solid var(--border-danger)",
              }}
            >
              <AlertTriangle
                className="w-4 h-4 shrink-0"
                style={{ color: "var(--accent-danger)" }}
                aria-hidden
              />
              <p className="text-sm flex-1 min-w-0" style={{ color: "var(--accent-danger)" }}>
                {failedTurn.error}
              </p>
              <button
                type="button"
                onClick={() => {
                  const turn = failedTurn;
                  setFailedTurn(null);
                  // The retry re-appends the user's message, so drop the
                  // copy this attempt already left behind.
                  setMessages((prev) =>
                    prev.filter((m) => m.id !== turn.userTempId),
                  );
                  void sendContent(turn.content, turn.images, turn.files ?? []);
                }}
                className="inline-flex items-center gap-1.5 px-3 py-2 rounded-[8px] text-xs font-semibold shrink-0"
                style={{
                  minHeight: 36,
                  border: "1px solid var(--border-danger)",
                  color: "var(--accent-danger)",
                }}
              >
                <RefreshCw className="w-3 h-3" aria-hidden />
                Retry
              </button>
            </div>
          )}
          {/* Live turn status: tool activity or a thinking indicator while
              the stream is in flight before the first token arrives. */}
          {sending && (
            <div
              role="status"
              aria-live="polite"
              className="flex items-center gap-2 pl-11"
              style={{ color: "var(--text-muted)" }}
            >
              <Loader2
                className="w-3.5 h-3.5 animate-spin"
                style={{ color: "var(--accent-primary)" }}
                aria-hidden
              />
              <span className="text-xs">{streamStatus ?? "Thinking…"}</span>
            </div>
          )}
          <div ref={messagesEndRef} />
        </div>

        {/* Shown only once the reader has left the live end of the thread —
            the counterpart to no longer auto-scrolling them. */}
        {!atBottom && (
          <div className="relative">
            <button
              type="button"
              onClick={jumpToLatest}
              className="absolute -top-12 right-4 inline-flex items-center gap-1.5 px-3 py-2 rounded-full text-xs font-medium shadow-lg"
              style={{
                background: "var(--claw-surface)",
                border: "1px solid var(--claw-border)",
                color: "var(--text-primary)",
              }}
            >
              <ChevronDown className="w-3.5 h-3.5" aria-hidden />
              Jump to latest
            </button>
          </div>
        )}

        {compact && (
          <QuickAskChips
            disabled={!activeConv || loadingMessages || sending}
            sending={sending}
            onPick={(text) => void sendContent(text, [])}
          />
        )}
        <ChatComposer
          autoFocus={compact}
          // Not while the thread loads: its arrival replaces the message list,
          // so a turn sent before it would vanish from view mid-stream. Nor
          // before the list answers, which may still pick the latest thread.
          // With no thread open, sending opens one — except in Quick Ask,
          // which is already opening its own fresh thread.
          disabled={!listLoaded || loadingMessages || (compact && !activeConv)}
          sending={sending}
          placeholder="What should I do?"
          onSend={(content, images, files) => void sendContent(content, images, files)}
          onStop={handleStop}
        />
      </div>

      <ConfirmDialog
        open={deleteTarget !== null}
        danger
        title="Delete conversation?"
        message={`"${deleteTarget?.title || "Untitled"}" and all of its messages will be permanently deleted. This cannot be undone.`}
        confirmLabel="Delete"
        onCancel={() => setDeleteTarget(null)}
        onConfirm={handleDeleteConversation}
      />
    </div>
  );
}
