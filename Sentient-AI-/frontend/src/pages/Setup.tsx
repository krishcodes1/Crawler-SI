/**
 * First-run setup, one decision per screen: "Hi, I'm Crawler" (the owner account), "Connect
 * Crawler's brain" (the one Claude key), "Let Crawler see and use your screen" (two Mac
 * permissions), "Crawler is setting itself up" (the setup chat, pages/setup/SetupChat.tsx) and
 * "You're set". Resumes at the right screen after a reload or a restart.
 *
 * Why it exists: the app routes everything here while the server reports needs_setup, so it must
 * work with no session at all, only the owner may finish it, and it has to be easy enough for
 * someone who has never set up software. Code holds the keys and switches: the key screen moves on
 * only after Claude really answered, and every checkmark comes from a check, never from the AI.
 * Telegram and the any-provider form are in Settings ("Add later").
 */

import { useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Link, Navigate } from "react-router-dom";
import { ArrowRight, CheckCircle2, ClipboardPaste, Eye, EyeOff, Hand, Loader2 } from "lucide-react";
import { Wordmark } from "@/components/Brand";
import { Worm } from "@/components/CrawlerStatus";
import ExternalAnchor from "@/components/ExternalAnchor";
import { ErrorAlert, ResultLine } from "@/components/FormFeedback";
import ThemeToggle from "@/components/ThemeToggle";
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
import SetupChat, { RestartButton } from "@/pages/setup/SetupChat";
import { GOOGLE_TYPE } from "@/pages/connectGuides";
import { askInChat } from "@/services/chatAsk";
import {
  clearStoredSecrets,
  completeSetup,
  createOwner,
  getCapabilities,
  getConnectors,
  getMacPermissions,
  getMe,
  getSetupStatus,
  logout,
  macPermissionAction,
  saveClaudeKey,
  type ClaudeKeyResult,
  type MacPermission,
  type MacPermissions,
} from "@/services/api";
import type { CapabilityStatus, SetupStatus } from "@/types";

export const CLAUDE_KEYS_URL = "https://platform.claude.com/keys/api-keys";
export const CLAUDE_BILLING_URL = "https://platform.claude.com/settings/billing";
const MAC_POLL_MS = 1500;
// The screen reached, so a reload (or Restart Crawler) comes back to it.
const STEP_KEY = "crawler.setup.step";

const STEPS = [
  { id: "owner", label: "Hello" },
  { id: "key", label: "Claude key" },
  { id: "screen", label: "Your screen" },
  { id: "chat", label: "Setting up" },
  { id: "done", label: "Done" },
] as const;
type StepId = (typeof STEPS)[number]["id"];
// The three counted steps ("Step 1 of 3"); the hello and the finish are not steps to do.
const COUNTED: StepId[] = ["key", "screen", "chat"];

function storedStep(): StepId {
  try {
    const s = sessionStorage.getItem(STEP_KEY);
    return s === "chat" || s === "done" ? s : "screen";
  } catch {
    return "screen";
  }
}

/** Where to begin, given what the server says and whether we hold a session. */
function startFrom(status: SetupStatus, hasSession: boolean): StepId | "done-setup" | "signin" {
  if (!status.needs_setup) return "done-setup";
  if (!status.has_owner) return "owner";
  // An owner exists: this browser either created it (resume after a reload)
  // or must sign in as it — nobody else can finish the wizard.
  if (!hasSession) return "signin";
  return status.provider_configured ? storedStep() : "key";
}

export default function Setup() {
  const [view, setView] = useState<"loading" | "wizard" | "signin" | "notowner" | "done-setup">("loading");
  const [step, setStep] = useState<StepId>("owner");
  const [suggestedName, setSuggestedName] = useState("");
  // Stored secrets the current ENCRYPTION_KEY can no longer open: the key screen offers to clear them.
  const [secretsUnreadable, setSecretsUnreadable] = useState(false);

  useEffect(() => {
    let cancelled = false;
    const hasSession = !!localStorage.getItem("auth_token");
    const begin = (start: StepId | "done-setup" | "signin") => {
      if (cancelled) return;
      if (start === "done-setup" || start === "signin") {
        setView(start);
      } else {
        setStep(start);
        setView("wizard");
      }
    };
    getSetupStatus()
      .then(async (status) => {
        if (!cancelled) {
          setSecretsUnreadable(status.secrets_unreadable);
          setSuggestedName(status.suggested_name ?? "");
        }
        const start = startFrom(status, hasSession);
        if (start !== "owner" && start !== "signin" && start !== "done-setup") {
          // Signed in while an owner exists — but not necessarily AS the owner. Every remaining
          // step is owner-only and would 403 for anyone else, so tell them to wait instead.
          const me = await getMe().catch(() => null);
          if (me?.is_admin === false) {
            if (!cancelled) setView("notowner");
            return;
          }
        }
        begin(start);
      })
      // Status unknown: fall back on the session. If an owner already exists, the owner step's
      // 409 says so in words.
      .catch(() => begin(hasSession ? "key" : "owner"));
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (view !== "wizard") return;
    try {
      sessionStorage.setItem(STEP_KEY, step);
    } catch {
      /* storage off: a reload starts at the screen step */
    }
  }, [view, step]);

  if (view === "done-setup") return <Navigate to="/" replace />;

  let content: ReactNode;
  if (view === "loading") {
    content = (
      <div className="flex justify-center py-16" role="status" aria-label="Loading setup">
        <Loader2 className="w-6 h-6 animate-spin" style={{ color: "var(--text-muted)" }} aria-hidden />
      </div>
    );
  } else if (view === "signin") {
    content = (
      <StepCard eyebrow="Owner account" title="Sign in to finish setup">
        <p className="text-sm mb-4" style={{ color: "var(--text-secondary)" }}>
          This Crawler already has an owner account, but setup was not finished. Sign in as the owner to pick up
          where you left off.
        </p>
        <Link to="/login" className={primaryCls} style={primaryStyle}>
          Sign in
        </Link>
      </StepCard>
    );
  } else if (view === "notowner") {
    content = (
      <StepCard eyebrow="Setup" title="Setup is in progress">
        <p className="text-sm mb-4" style={{ color: "var(--text-secondary)" }}>
          The owner is still setting up this Crawler. Ask them to finish, then sign in again.
        </p>
        <button type="button" onClick={() => logout()} className={secondaryCls} style={secondaryStyle}>
          Sign out
        </button>
      </StepCard>
    );
  } else if (step === "owner") {
    content = <OwnerStep suggestedName={suggestedName} onDone={() => setStep("key")} />;
  } else if (step === "key") {
    content = (
      <KeyStep
        secretsUnreadable={secretsUnreadable}
        onSecretsCleared={() => setSecretsUnreadable(false)}
        onDone={() => setStep("screen")}
      />
    );
  } else if (step === "screen") {
    content = <ScreenStep onNext={() => setStep("chat")} />;
  } else if (step === "chat") {
    content = (
      <StepCard
        stepId="chat"
        eyebrow={stepEyebrow("chat")}
        title="Crawler is setting itself up"
        intro="Crawler will talk you through the rest. Click the buttons it shows you; the checklist ticks itself when Crawler sees each step working."
        action={
          <button type="button" onClick={() => setStep("done")} className={primaryCls} style={primaryStyle}>
            I&apos;m done
            <ArrowRight className="w-4 h-4" aria-hidden />
          </button>
        }
      >
        <SetupChat />
      </StepCard>
    );
  } else {
    content = <DoneStep />;
  }

  const wide = view === "wizard" && step === "chat";
  return (
    <div
      className="relative min-h-screen flex justify-center px-4 py-6 sm:p-6"
      style={{
        background: "radial-gradient(ellipse at 50% 0%, var(--accent-glow), transparent 55%), var(--bg-primary)",
      }}
    >
      <div className="absolute top-4 right-4">
        <ThemeToggle />
      </div>
      <main className={`w-full ${wide ? "max-w-[1180px] pt-12" : "max-w-[640px] pt-10"} flex flex-col gap-5`}>
        {!wide && (
          <div className="flex flex-col items-center gap-2 text-center">
            <Wordmark height={48} />
          </div>
        )}
        {view === "wizard" && (
          <>
            <Progress current={step} />
            {/* Announces the new screen to screen readers each time `step` changes. */}
            <div aria-live="polite" className="sr-only">
              {stepAnnouncement(step)}
            </div>
          </>
        )}
        {content}
      </main>
    </div>
  );
}

function Progress({ current }: { current: StepId }) {
  const index = STEPS.findIndex((s) => s.id === current);
  return (
    <ol aria-label="Setup progress" className="grid grid-cols-5 gap-1.5">
      {STEPS.map((s, i) => {
        const isCurrent = i === index;
        return (
          <li key={s.id} aria-current={isCurrent ? "step" : undefined} className="flex flex-col gap-1.5 min-w-0">
            <span
              aria-hidden
              className="h-1.5 rounded-full"
              style={{ background: i <= index ? "var(--accent-primary)" : "var(--claw-border)" }}
            />
            <span
              className={`text-xs truncate ${isCurrent ? "" : "sr-only sm:not-sr-only"}`}
              style={{ color: isCurrent ? "var(--text-primary)" : "var(--text-muted)" }}
            >
              {s.label}
            </span>
          </li>
        );
      })}
    </ol>
  );
}

function stepEyebrow(id: StepId): string {
  const n = COUNTED.indexOf(id);
  return n < 0 ? "" : `Step ${n + 1} of ${COUNTED.length}`;
}

function stepAnnouncement(id: StepId): string {
  const label = STEPS.find((s) => s.id === id)?.label ?? "";
  const eyebrow = stepEyebrow(id);
  return eyebrow ? `${eyebrow}: ${label}` : label;
}

function StepCard({
  stepId,
  eyebrow,
  title,
  intro,
  action,
  children,
  footer,
}: {
  // The active step's id, so focus moves to the heading again on every step change.
  stepId?: StepId;
  eyebrow: string;
  title: string;
  intro?: string;
  /** A button beside the title (the setup chat's "I'm done"). */
  action?: ReactNode;
  children: ReactNode;
  footer?: ReactNode;
}) {
  const headingRef = useRef<HTMLHeadingElement>(null);
  // Move focus to the new step's heading whenever the step changes, so screen-reader and keyboard
  // users land on the new content. A step with its own focus target takes it back afterwards
  // (child effects flush before the parent's).
  useEffect(() => {
    headingRef.current?.focus();
  }, [stepId]);

  return (
    <section className="rounded-[14px] p-5 sm:p-7" style={panelStyle}>
      <div className="flex items-start justify-between gap-4">
        <div className="min-w-0">
          {eyebrow && <div className="eyebrow mb-1">{eyebrow}</div>}
          <h2 ref={headingRef} tabIndex={-1} className="mb-2 text-2xl">
            {title}
          </h2>
        </div>
        {action}
      </div>
      {intro && (
        <p className="text-base mb-5" style={{ color: "var(--text-secondary)" }}>
          {intro}
        </p>
      )}
      {children}
      {footer && <div className="flex items-center justify-between gap-3 flex-wrap mt-6">{footer}</div>}
    </section>
  );
}

const big = { ...primaryStyle, minHeight: 52, fontSize: 16 };

// ---------------------------------------------------------------- 1. hello + owner

function OwnerStep({ suggestedName, onDone }: { suggestedName: string; onDone: () => void }) {
  const nameId = useId();
  const emailId = useId();
  const passwordId = useId();
  const passwordHelpId = useId();
  const [name, setName] = useState(suggestedName);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const firstRef = useRef<HTMLInputElement>(null);

  // The wizard's entry point: focus the first empty field rather than the heading.
  useEffect(() => {
    firstRef.current?.focus();
  }, []);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setError("");
    setBusy(true);
    try {
      await createOwner({ name: name.trim(), email: email.trim(), password });
      onDone();
    } catch (err) {
      setError(errorText(err, "The owner account could not be created."));
      setBusy(false);
    }
  };

  return (
    <StepCard
      stepId="owner"
      eyebrow=""
      title="Hi, I'm Crawler."
      intro="I do things on your computer for you, like answering email and booking a table. Let's get me ready; it takes about five minutes."
    >
      {error && <ErrorAlert>{error}</ErrorAlert>}
      <form onSubmit={submit} className="flex flex-col gap-3.5">
        <div>
          <label htmlFor={nameId} className={labelCls}>
            Your name
          </label>
          <input
            id={nameId}
            ref={suggestedName ? undefined : firstRef}
            type="text"
            autoComplete="name"
            value={name}
            onChange={(e) => setName(e.target.value)}
            className={inputCls}
            style={inputStyle}
            required
          />
        </div>
        <div>
          <label htmlFor={emailId} className={labelCls}>
            Your email (you sign in with it)
          </label>
          <input
            id={emailId}
            ref={suggestedName ? firstRef : undefined}
            type="email"
            autoComplete="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            className={inputCls}
            style={inputStyle}
            placeholder="you@gmail.com"
            required
          />
        </div>
        <div>
          <label htmlFor={passwordId} className={labelCls}>
            Make up a password for Crawler
          </label>
          <div className="flex gap-2">
            <input
              id={passwordId}
              type={showPassword ? "text" : "password"}
              autoComplete="new-password"
              aria-describedby={passwordHelpId}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className={inputCls}
              style={inputStyle}
              minLength={8}
              required
            />
            <button
              type="button"
              onClick={() => setShowPassword((v) => !v)}
              aria-pressed={showPassword}
              className={secondaryCls}
              style={secondaryStyle}
            >
              {showPassword ? <EyeOff className="w-4 h-4" aria-hidden /> : <Eye className="w-4 h-4" aria-hidden />}
              {showPassword ? "Hide" : "Show"}
            </button>
          </div>
          <p id={passwordHelpId} className="text-xs mt-1.5" style={{ color: "var(--text-muted)" }}>
            At least 8 characters. Only you need it, to sign in to Crawler.
          </p>
        </div>
        <div className="flex justify-end mt-2">
          <button type="submit" disabled={busy} className={primaryCls} style={big}>
            {busy ? <Loader2 className="w-4 h-4 animate-spin" aria-hidden /> : null}
            Get started
            <ArrowRight className="w-4 h-4" aria-hidden />
          </button>
        </div>
      </form>
    </StepCard>
  );
}

// ---------------------------------------------------------------- 2. the Claude key

function KeyStep({
  secretsUnreadable,
  onSecretsCleared,
  onDone,
}: {
  secretsUnreadable: boolean;
  onSecretsCleared: () => void;
  onDone: () => void;
}) {
  const fieldId = useId();
  const [key, setKey] = useState("");
  const [showKey, setShowKey] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<ClaudeKeyResult | null>(null);
  const [note, setNote] = useState("");
  const [clearError, setClearError] = useState("");

  const check = async (value: string, fromClipboard: boolean) => {
    setBusy(true);
    setResult(null);
    setNote("");
    try {
      const r = await saveClaudeKey(value);
      setResult(r);
      if (r.ok) {
        setKey("");
        // The key sat on the clipboard; it need not stay there.
        if (fromClipboard) void navigator.clipboard?.writeText("").catch(() => {});
      }
    } catch (err) {
      setResult({ ok: false, code: "other", error: errorText(err, "Crawler couldn't check that key.") });
    } finally {
      setBusy(false);
    }
  };

  // Reads the clipboard on this click only.
  const paste = async () => {
    let text: string;
    try {
      text = (await navigator.clipboard.readText()).trim();
    } catch {
      setNote("Crawler couldn't read what you copied. Click in the box below and press ⌘V instead.");
      return;
    }
    if (!text) {
      setNote("Nothing is copied yet. On the Claude page, click Copy next to your new key.");
      return;
    }
    setKey(text);
    await check(text, true);
  };

  const clear = async () => {
    setClearError("");
    try {
      await clearStoredSecrets();
      onSecretsCleared();
    } catch (err) {
      setClearError(errorText(err, "The old keys could not be cleared."));
    }
  };

  const connected = result?.ok === true;
  return (
    <StepCard
      stepId="key"
      eyebrow={stepEyebrow("key")}
      title="Connect Crawler's brain"
      intro="Crawler thinks with Claude. It needs a Claude key: a long code that lets Crawler use your Claude account. Anthropic bills that account for what Crawler uses."
      footer={
        connected ? (
          <>
            <span />
            <button type="button" onClick={onDone} className={primaryCls} style={big}>
              Continue
              <ArrowRight className="w-4 h-4" aria-hidden />
            </button>
          </>
        ) : undefined
      }
    >
      {secretsUnreadable && (
        <ErrorAlert>
          Crawler has old saved keys it can no longer open.{" "}
          <button type="button" className="underline font-medium" onClick={() => void clear()}>
            Clear stored keys
          </button>
          {clearError && <span className="block mt-1">{clearError}</span>}
        </ErrorAlert>
      )}
      {connected ? (
        <ResultLine ok>Connected. Key ending in …{result.last4}</ResultLine>
      ) : (
        <div className="flex flex-col gap-4">
          <div>
            <ExternalAnchor href={CLAUDE_KEYS_URL} variant="action" label="Get my Claude key">
              Get my Claude key
            </ExternalAnchor>
          </div>
          <ol className="list-decimal pl-5 space-y-2 text-base" style={{ color: "var(--text-secondary)" }}>
            <li>The Claude page opens in your browser. Sign in, or make an account.</li>
            <li>
              Click <strong>Create key</strong>. If it first asks how you&apos;ll connect, pick{" "}
              <strong>Continue with an API key</strong> (or <strong>Somewhere else</strong>). Name it Crawler.
            </li>
            <li>
              Click <strong>Copy</strong>, come back here and press <strong>Paste key</strong>.
            </li>
          </ol>
          <div>
            <button type="button" onClick={() => void paste()} disabled={busy} className={primaryCls} style={big}>
              {busy ? <Loader2 className="w-4 h-4 animate-spin" aria-hidden /> : <ClipboardPaste className="w-5 h-5" aria-hidden />}
              Paste key
            </button>
          </div>
          {note && (
            <p role="status" className="text-sm" style={{ color: "var(--text-secondary)" }}>
              {note}
            </p>
          )}
          <form
            onSubmit={(e) => {
              e.preventDefault();
              if (key.trim()) void check(key, false);
            }}
          >
            <label htmlFor={fieldId} className={labelCls}>
              Or paste it here
            </label>
            <div className="flex gap-2">
              <input
                id={fieldId}
                type={showKey ? "text" : "password"}
                value={key}
                onChange={(e) => setKey(e.target.value)}
                className={inputCls}
                style={inputStyle}
                autoComplete="off"
                spellCheck={false}
                placeholder="sk-ant-…"
              />
              <button
                type="button"
                onClick={() => setShowKey((v) => !v)}
                aria-pressed={showKey}
                aria-label={showKey ? "Hide key" : "Show key"}
                className={secondaryCls}
                style={secondaryStyle}
              >
                {showKey ? <EyeOff className="w-4 h-4" aria-hidden /> : <Eye className="w-4 h-4" aria-hidden />}
              </button>
              <button type="submit" disabled={busy || !key.trim()} className={secondaryCls} style={secondaryStyle}>
                Connect
              </button>
            </div>
          </form>
          {busy && (
            <p role="status" className="inline-flex items-center gap-2 text-sm" style={{ color: "var(--text-muted)" }}>
              <Loader2 className="w-4 h-4 animate-spin" aria-hidden />
              Checking your key with Claude…
            </p>
          )}
          {result && !result.ok && (
            <div className="flex flex-col items-start gap-2">
              <ResultLine ok={false}>{result.error}</ResultLine>
              {result.code === "no_credit" && (
                <ExternalAnchor href={CLAUDE_BILLING_URL} variant="action" label="Add credit">
                  Add credit
                </ExternalAnchor>
              )}
            </div>
          )}
        </div>
      )}
    </StepCard>
  );
}

// ---------------------------------------------------------------- 3. the Mac permissions

const PERMISSION_ROWS: { name: MacPermission; title: string; why: string; where: string }[] = [
  {
    name: "screen_recording",
    title: "Screen Recording",
    why: "So Crawler can see what's on your screen.",
    where: "Privacy & Security → Screen & System Audio Recording",
  },
  {
    name: "accessibility",
    title: "Accessibility",
    why: "So Crawler can click and type for you.",
    where: "Privacy & Security → Accessibility",
  },
];

function ScreenStep({ onNext }: { onNext: () => void }) {
  const [mac, setMac] = useState<MacPermissions | null>(null);
  const [error, setError] = useState("");
  // Screen Recording reaches a running app only after it restarts, so the Restart button shows
  // once the owner acted on it, or once it is seen to flip to granted.
  const [actedOnScreen, setActedOnScreen] = useState(false);
  const [sawScreenOff, setSawScreenOff] = useState(false);

  useEffect(() => {
    let alive = true;
    const load = () =>
      getMacPermissions()
        .then((m) => {
          if (!alive) return;
          setMac(m);
          setError("");
          if (m.permissions.screen_recording !== "granted") setSawScreenOff(true);
        })
        .catch((err) => {
          if (alive) setError(errorText(err, "Crawler couldn't check your Mac's settings."));
        });
    void load();
    const timer = window.setInterval(() => void load(), MAC_POLL_MS);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, []);

  const act = async (name: MacPermission, action: "request" | "show") => {
    if (name === "screen_recording") setActedOnScreen(true);
    try {
      await macPermissionAction(name, action);
    } catch (err) {
      setError(errorText(err, "System Settings did not open."));
    }
  };

  const granted = (name: MacPermission) => mac?.permissions[name] === "granted";
  const allOn = granted("screen_recording") && granted("accessibility");
  const showRestart = mac?.mac && (actedOnScreen || (sawScreenOff && granted("screen_recording")));

  return (
    <StepCard
      stepId="screen"
      eyebrow={stepEyebrow("screen")}
      title="Let Crawler see and use your screen"
      intro="So Crawler can work in your apps the way you do. Your Mac asks you to allow two things."
      footer={
        <>
          <span />
          {allOn || mac?.mac === false ? (
            <button type="button" onClick={onNext} className={primaryCls} style={big}>
              Continue
              <ArrowRight className="w-4 h-4" aria-hidden />
            </button>
          ) : (
            <button type="button" onClick={onNext} className={secondaryCls} style={secondaryStyle}>
              Skip for now
            </button>
          )}
        </>
      }
    >
      {error && <ErrorAlert>{error}</ErrorAlert>}
      {mac === null && !error ? (
        <p role="status" className="text-sm" style={{ color: "var(--text-muted)" }}>
          Checking your Mac…
        </p>
      ) : mac?.mac === false ? (
        <p className="text-base" style={{ color: "var(--text-secondary)" }}>
          Nothing to do here: this part is only for Macs.
        </p>
      ) : (
        <div className="flex flex-col gap-4">
          <ul className="flex flex-col gap-3" aria-label="Mac permissions">
            {PERMISSION_ROWS.map((row) => {
              const state = mac?.permissions[row.name] ?? "unknown";
              return (
                <li
                  key={row.name}
                  className="rounded-[12px] p-4 flex flex-col gap-2"
                  style={{ background: "var(--bg-input)", border: "1px solid var(--claw-border)" }}
                >
                  <div className="flex items-center gap-3">
                    {state === "granted" ? (
                      <CheckCircle2 className="w-6 h-6 shrink-0" style={{ color: "var(--accent-success)" }} aria-hidden />
                    ) : (
                      <span className="w-6 h-6 shrink-0 rounded-full" style={{ border: "2px solid var(--claw-border)" }} aria-hidden />
                    )}
                    <div className="flex-1 min-w-0">
                      <div className="text-base font-semibold">{row.title}</div>
                      <div className="text-sm" style={{ color: "var(--text-secondary)" }}>
                        {row.why}
                      </div>
                    </div>
                    <span className="text-sm font-medium" style={{ color: state === "granted" ? "var(--accent-success)" : "var(--text-muted)" }}>
                      {state === "granted" ? "On" : state === "denied" ? "Not on yet" : "Couldn't check"}
                    </span>
                  </div>
                  {state !== "granted" && (
                    <>
                      <p className="text-sm" style={{ color: "var(--text-secondary)" }}>
                        In System Settings, open <strong>{row.where}</strong> and switch on <strong>Crawler AI</strong>.
                      </p>
                      <div className="flex gap-2 flex-wrap">
                        <button
                          type="button"
                          onClick={() => void act(row.name, "request")}
                          className={primaryCls}
                          style={primaryStyle}
                          aria-label={`Turn on ${row.title}`}
                        >
                          Turn on
                        </button>
                        <button
                          type="button"
                          onClick={() => void act(row.name, "show")}
                          className={secondaryCls}
                          style={secondaryStyle}
                          aria-label={`Show me where to turn on ${row.title}`}
                        >
                          Show me where
                        </button>
                      </div>
                    </>
                  )}
                </li>
              );
            })}
          </ul>
          {showRestart && (
            <RestartButton why="Switched on Screen Recording? Crawler needs a quick restart before it can see your screen." />
          )}
          <p className="text-sm" style={{ color: "var(--text-muted)" }}>
            About once a month your Mac asks again whether Crawler may keep seeing your screen. Click Allow.
          </p>
        </div>
      )}
    </StepCard>
  );
}

// ---------------------------------------------------------------- 5. you're set

function dollars(n: number): string {
  return `$${Number.isInteger(n) ? n : n.toFixed(2)}`;
}

function DoneStep() {
  const [caps, setCaps] = useState<CapabilityStatus[] | null>(null);
  const [google, setGoogle] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let alive = true;
    getCapabilities()
      .then((c) => alive && setCaps(c))
      .catch(() => alive && setCaps([]));
    getConnectors()
      .then((list) => alive && setGoogle(list.some((c) => c.connector_type === GOOGLE_TYPE && c.is_active && !c.needs_reconnect)))
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, []);

  const finish = async (to: string, ask?: string) => {
    setBusy(true);
    setError("");
    try {
      await completeSetup({ allow_registration: false });
      try {
        sessionStorage.removeItem(STEP_KEY);
      } catch {
        /* nothing stored */
      }
      if (ask) askInChat(ask);
      // A full load: the app decides whether to show /setup from a status it fetches once at start.
      window.location.assign(to);
    } catch (err) {
      setError(errorText(err, "Setup could not be completed."));
      setBusy(false);
    }
  };

  const daily = caps?.find((c) => c.key === "daily_spend_cap");
  const purchases = caps?.find((c) => c.key === "purchases");
  const limitCents = Number(daily?.settings?.daily_limit_cents ?? 500);
  const perPurchase = Number(purchases?.settings?.per_purchase_cap_usd ?? 25);
  const perDay = Number(purchases?.settings?.per_day_cap_usd ?? 50);

  return (
    <StepCard stepId="done" eyebrow="" title="You're set">
      {error && <ErrorAlert>{error}</ErrorAlert>}
      <div className="flex items-center gap-4 mb-5">
        <Worm state="watching" size={72} />
        <p className="text-base" style={{ color: "var(--text-secondary)" }}>
          Look for this worm at the edge of your screen. That&apos;s Crawler: it shows what it&apos;s doing, like
          &quot;Watching your email&quot;.
        </p>
      </div>

      <ul className="flex flex-col gap-2 text-base mb-5" aria-label="Your limits">
        {caps !== null && (
          <li className="flex items-center gap-2 flex-wrap">
            {daily?.enabled === false
              ? "There is no daily limit on what Crawler spends on AI."
              : `Crawler spends at most ${dollars(limitCents / 100)} a day on AI.`}
            <button
              type="button"
              onClick={() => void finish("/settings?tab=permissions")}
              disabled={busy}
              className="underline text-sm font-semibold"
              style={{ color: "var(--accent-primary)" }}
            >
              Change
            </button>
          </li>
        )}
        {caps !== null && (
          <li>
            {purchases?.enabled
              ? `Crawler may buy things: at most ${dollars(perPurchase)} each and ${dollars(perDay)} a day, and it always shows you the checkout first.`
              : "Buying things is off: Crawler can't buy anything."}
          </li>
        )}
      </ul>

      <div
        className="rounded-[12px] p-4 mb-6 flex items-start gap-3"
        style={{ background: "var(--fill-danger)", border: "1px solid var(--border-danger)" }}
      >
        <Hand className="w-7 h-7 shrink-0" style={{ color: "var(--accent-danger)" }} aria-hidden />
        <div>
          <div className="text-lg font-semibold" style={{ color: "var(--accent-danger)" }}>
            To stop Crawler at any time
          </div>
          <p className="text-base" style={{ color: "var(--text-primary)" }}>
            Press the square <strong>Stop</strong> button (■) next to where you type to Crawler, or just move your
            mouse: Crawler stops the moment you take over.
          </p>
        </div>
      </div>

      <div className="flex justify-end">
        {google ? (
          <button
            type="button"
            onClick={() => void finish("/chat", "What's on my calendar tomorrow?")}
            disabled={busy}
            className={primaryCls}
            style={big}
          >
            {busy && <Loader2 className="w-4 h-4 animate-spin" aria-hidden />}
            Show me tomorrow&apos;s calendar
            <ArrowRight className="w-4 h-4" aria-hidden />
          </button>
        ) : (
          <button type="button" onClick={() => void finish("/")} disabled={busy} className={primaryCls} style={big}>
            {busy && <Loader2 className="w-4 h-4 animate-spin" aria-hidden />}
            Start using Crawler
            <ArrowRight className="w-4 h-4" aria-hidden />
          </button>
        )}
      </div>
    </StepCard>
  );
}
