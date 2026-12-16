/**
 * First-run setup, step 3 of 3: "Crawler is setting itself up". On the left a checklist read only
 * from real state (setup status, the Mac permissions, connectors, triggers, capabilities); on the
 * right the Chat page in setup mode, where Crawler talks the owner through the rest and proposes
 * one step card at a time.
 *
 * Why it exists: the AI may only PROPOSE (SECURITY.md S4, S5). A reply's [[card:…]] tag shows a
 * card from a fixed list (cards.ts); the card's words, button and action are code here, the owner
 * clicks, and a step is ticked only when the polled state says so, never because a reply says it
 * worked. Every card has Not now; a card whose action failed twice offers Skip for now instead.
 * Also exports RestartButton, which the Mac permissions screen (Setup.tsx) uses too.
 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useId,
  useState,
  type CSSProperties,
  type ReactNode,
} from "react";
import { CheckCircle2, Circle, Loader2, MinusCircle, RotateCw } from "lucide-react";
import Chat from "@/pages/Chat";
import { ContinueWithGoogle } from "@/pages/Connectors";
import { GOOGLE_TYPE } from "@/pages/connectGuides";
import { signInMethods } from "@/pages/connectorCatalog";
import MarkdownMessage from "@/components/MarkdownMessage";
import { ResultLine } from "@/components/FormFeedback";
import { errorText, inputCls, inputStyle, labelCls, primaryCls, primaryStyle, secondaryCls, secondaryStyle } from "@/components/formStyles";
import { useActivity } from "@/hooks/useActivity";
import {
  getCapabilities,
  getConnectorTypes,
  getConnectors,
  getMacPermissions,
  getSetupStatus,
  listTriggers,
  macPermissionAction,
  openSignInSites,
  restartCrawler,
  updateCapabilities,
  watchMyEmail,
  type MacPermissions,
} from "@/services/api";
import type { CapabilityStatus, ConnectorTypeInfo, TriggerItem } from "@/types";
import { CARD_IDS, parseReply, plainSites, type CardId, type ProposedCard } from "./cards";

const POLL_MS = 3000;
const KICKOFF = "Hi Crawler! Please help me finish setting you up.";
// The "Use my browser" switch, once that capability is in this build; no card without it.
const USE_MY_BROWSER = /use my (own |everyday )?browser/i;

// ---------------------------------------------------------------- real state

interface Facts {
  loaded: boolean;
  claudeKey: boolean;
  google: "done" | "reconnect" | "no";
  googleEntry: ConnectorTypeInfo | null;
  emailTrigger: TriggerItem | null;
  mac: MacPermissions | null;
  useBrowser: CapabilityStatus | null;
}

const NO_FACTS: Facts = {
  loaded: false,
  claudeKey: false,
  google: "no",
  googleEntry: null,
  emailTrigger: null,
  mac: null,
  useBrowser: null,
};

/** Polls what is really set up. A source that fails keeps its last answer. */
function useFacts(): { facts: Facts; refresh: () => void } {
  const [facts, setFacts] = useState<Facts>(NO_FACTS);
  const [tick, setTick] = useState(0);
  const refresh = useCallback(() => setTick((n) => n + 1), []);

  useEffect(() => {
    let alive = true;
    const load = async () => {
      const [status, connectors, types, triggers, mac, caps] = await Promise.allSettled([
        getSetupStatus(),
        getConnectors(),
        getConnectorTypes(),
        listTriggers(),
        getMacPermissions(),
        getCapabilities(),
      ]);
      if (!alive) return;
      setFacts((prev) => {
        const next = { ...prev, loaded: true };
        if (status.status === "fulfilled") next.claudeKey = status.value.provider_configured;
        if (connectors.status === "fulfilled") {
          const google = connectors.value.find(
            (c) => c.connector_type === GOOGLE_TYPE && c.is_active && c.available !== false,
          );
          next.google = !google ? "no" : google.needs_reconnect ? "reconnect" : "done";
        }
        if (types.status === "fulfilled") next.googleEntry = types.value.find((t) => t.key === GOOGLE_TYPE) ?? null;
        if (triggers.status === "fulfilled") {
          next.emailTrigger =
            triggers.value.find((t) => t.source === "email.new" && t.status === "active") ?? null;
        }
        if (mac.status === "fulfilled") next.mac = mac.value;
        if (caps.status === "fulfilled") {
          next.useBrowser = caps.value.find((c) => USE_MY_BROWSER.test(c.label)) ?? null;
        }
        return next;
      });
    };
    void load();
    const timer = window.setInterval(() => void load(), POLL_MS);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [tick]);

  return { facts, refresh };
}

interface SetupContextValue {
  facts: Facts;
  refresh: () => void;
  /** Steps the owner put off (Not now / Skip for now). */
  skipped: CardId[];
  skip: (id: CardId) => void;
  /** Sign in once: the sites opened in Crawler's browser (the server said so). */
  signInOpened: boolean;
  setSignInOpened: (v: boolean) => void;
}

const SetupContext = createContext<SetupContextValue | null>(null);

function useSetup(): SetupContextValue {
  const ctx = useContext(SetupContext);
  if (!ctx) throw new Error("SetupContext missing");
  return ctx;
}

function macReady(mac: MacPermissions | null): boolean {
  return !!mac && mac.permissions.screen_recording === "granted" && mac.permissions.accessibility === "granted";
}

/** Whether code has verified a step. Never what a reply said. */
function isDone(id: CardId, ctx: Pick<SetupContextValue, "facts" | "signInOpened">): boolean {
  const { facts } = ctx;
  switch (id) {
    case "google":
      return facts.google === "done";
    case "watch_email":
      return !!facts.emailTrigger;
    case "test_email":
      return !!facts.emailTrigger?.last_fired_at;
    case "sign_in":
      return ctx.signInOpened;
    case "texts":
      return facts.mac?.permissions.full_disk_access === "granted";
    case "use_browser":
      return !!facts.useBrowser?.enabled;
  }
}

function shown(id: CardId, facts: Facts): boolean {
  if (id === "use_browser") return !!facts.useBrowser;
  if (id === "texts") return facts.mac?.mac !== false;
  return true;
}

// ---------------------------------------------------------------- shared bits

const cardStyle: CSSProperties = {
  background: "var(--bg-input)",
  border: "1px solid var(--claw-border)",
};
const bigText = "text-[15px] leading-relaxed";

/** Two failures, then the action makes way for Skip for now. */
function useTries() {
  const [failures, setFailures] = useState(0);
  return { failed: () => setFailures((n) => n + 1), worn: failures >= 2 };
}

function Busy() {
  return <Loader2 className="w-4 h-4 animate-spin" aria-hidden />;
}

function sleep(ms: number) {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

/** Wait for this backend to go away and come back (the Mac app restarts it), then reload. */
async function reloadWhenBack() {
  for (let i = 0; i < 20; i++) {
    try {
      await getSetupStatus();
      await sleep(500);
    } catch {
      break;
    }
  }
  for (let i = 0; i < 90; i++) {
    try {
      await getSetupStatus();
      window.location.reload();
      return;
    } catch {
      await sleep(1000);
    }
  }
  window.location.reload();
}

/** A big Restart Crawler button. Under the Mac app the backend restarts by itself and the page
 *  reloads; anywhere else it says how to quit and reopen. */
export function RestartButton({ why }: { why: string }) {
  const [phase, setPhase] = useState<"idle" | "restarting" | "manual" | "failed">("idle");
  const restart = async () => {
    setPhase("restarting");
    try {
      const r = await restartCrawler();
      if (!r.restarting) {
        setPhase("manual");
        return;
      }
      await reloadWhenBack();
    } catch {
      setPhase("failed");
    }
  };
  return (
    <div className="flex flex-col gap-2">
      <p className={bigText} style={{ color: "var(--text-secondary)" }}>
        {why}
      </p>
      <button
        type="button"
        onClick={() => void restart()}
        disabled={phase === "restarting"}
        className={primaryCls}
        style={{ ...primaryStyle, minHeight: 56, fontSize: 17 }}
      >
        {phase === "restarting" ? <Busy /> : <RotateCw className="w-5 h-5" aria-hidden />}
        {phase === "restarting" ? "Restarting… back in a few seconds" : "Restart Crawler"}
      </button>
      {(phase === "manual" || phase === "failed") && (
        <p role="status" className={bigText} style={{ color: "var(--text-secondary)" }}>
          Please quit Crawler (Crawler AI menu, then Quit) and open it again. Setup picks up where you left off.
        </p>
      )}
    </div>
  );
}

function NotNow({ id, label = "Not now" }: { id: CardId; label?: string }) {
  const { skip } = useSetup();
  return (
    <button type="button" onClick={() => skip(id)} className={secondaryCls} style={secondaryStyle}>
      {label}
    </button>
  );
}

// ---------------------------------------------------------------- the cards

const TITLES: Record<CardId, string> = {
  google: "Continue with Google",
  watch_email: "Watch my email",
  test_email: "Send me a test email",
  sign_in: "Sign in once",
  texts: "Answer my texts (optional)",
  use_browser: "Use my browser (optional)",
};

const DONE: Record<CardId, string> = {
  google: "Google is connected.",
  watch_email: "Crawler is watching your email.",
  test_email: "Got it! Crawler received your email.",
  sign_in: "The sites are open in Crawler's browser. Sign in there; Crawler waits.",
  texts: "Crawler can read your texts.",
  use_browser: "Crawler may use your browser.",
};

function GoogleCard() {
  const { facts, refresh } = useSetup();
  const entry = facts.googleEntry;
  if (!entry || !signInMethods(entry).includes("oauth")) {
    return (
      <p className={bigText} style={{ color: "var(--text-secondary)" }}>
        Google sign-in isn&apos;t set up on this Crawler yet. You can connect Google later on the Apps page.
      </p>
    );
  }
  return (
    <>
      <p className={bigText} style={{ color: "var(--text-secondary)" }}>
        {facts.google === "reconnect"
          ? "Google asked you to sign in again. Google's own window opens; sign in there."
          : "Connects your Gmail and Calendar. Google's own window opens; you sign in there, not here."}
      </p>
      <ContinueWithGoogle entry={entry} onConnected={refresh} />
    </>
  );
}

function WatchEmailCard() {
  const { facts, refresh, skip } = useSetup();
  const sendersId = useId();
  const bookId = useId();
  const [senders, setSenders] = useState("");
  const [book, setBook] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const tries = useTries();
  if (facts.google !== "done") {
    return (
      <p className={bigText} style={{ color: "var(--text-secondary)" }}>
        First connect Google, so Crawler has your Gmail to watch.
      </p>
    );
  }
  const run = async () => {
    setBusy(true);
    setError("");
    try {
      await watchMyEmail({ senders: senders.split(/[\s,;]+/).filter(Boolean), book_without_asking: book });
      refresh();
    } catch (err) {
      const missing = (err as { status?: number }).status === 404;
      setError(missing ? "This Crawler can't watch email yet. It needs an update." : errorText(err, "That didn't work."));
      tries.failed();
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <p className={bigText} style={{ color: "var(--text-secondary)" }}>
        When you email Crawler from these addresses, it does what you ask and replies to you. Mail from anyone else is
        only read, never obeyed.
      </p>
      <div>
        <label htmlFor={sendersId} className={labelCls}>
          Other addresses that may ask Crawler (optional)
        </label>
        <input
          id={sendersId}
          type="text"
          value={senders}
          onChange={(e) => setSenders(e.target.value)}
          className={inputCls}
          style={inputStyle}
          placeholder="me@work.com, partner@gmail.com"
          autoComplete="off"
        />
      </div>
      <label htmlFor={bookId} className="flex items-start gap-3 cursor-pointer">
        <input
          id={bookId}
          type="checkbox"
          checked={book}
          onChange={(e) => setBook(e.target.checked)}
          className="mt-1 w-5 h-5 shrink-0"
          style={{ accentColor: "var(--accent-primary)" }}
        />
        <span className={bigText}>Book free restaurant tables without asking me first. Crawler never pays without asking.</span>
      </label>
      {error && <ResultLine ok={false}>{error}</ResultLine>}
      <div className="flex gap-3 flex-wrap">
        {tries.worn ? (
          <button type="button" onClick={() => skip("watch_email")} className={primaryCls} style={primaryStyle}>
            Skip for now
          </button>
        ) : (
          <button type="button" onClick={() => void run()} disabled={busy} className={primaryCls} style={primaryStyle}>
            {busy && <Busy />}
            {error ? "Try again" : "Watch my email"}
          </button>
        )}
        <NotNow id="watch_email" />
      </div>
    </>
  );
}

/** Seconds since the newest activity line about email ("checked Gmail"), if any. */
function emailCheckedAt(recent: { at: string; text: string }[]): number | null {
  const times = recent.filter((r) => /gmail|e-?mail|inbox/i.test(r.text)).map((r) => Date.parse(r.at));
  const newest = Math.max(...times.filter((t) => !Number.isNaN(t)));
  return Number.isFinite(newest) ? newest : null;
}

function useNow(ms: number): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), ms);
    return () => window.clearInterval(timer);
  }, [ms]);
  return now;
}

function TestEmailCard() {
  const { facts } = useSetup();
  const view = useActivity(POLL_MS);
  const now = useNow(1000);
  if (!facts.emailTrigger) {
    return (
      <p className={bigText} style={{ color: "var(--text-secondary)" }}>
        First turn on Watch my email.
      </p>
    );
  }
  const checked = view.kind === "ok" ? emailCheckedAt(view.data.recent) : null;
  const ago = checked === null ? null : Math.max(0, Math.round((now - checked) / 1000));
  return (
    <>
      <p className={bigText} style={{ color: "var(--text-secondary)" }}>
        From one of the addresses you listed, email your Gmail something like{" "}
        <strong>What&apos;s on my calendar tomorrow?</strong> Send it from a different address than the Gmail itself:
        Crawler skips mail you sent yourself.
      </p>
      <p role="status" className="inline-flex items-center gap-2 text-sm" style={{ color: "var(--text-muted)" }}>
        <Busy />
        {ago === null ? "Watching your email…" : `Watching your email · checked ${ago} s ago`}
      </p>
      <div className="flex gap-3 flex-wrap">
        <NotNow id="test_email" label="Skip for now" />
      </div>
    </>
  );
}

function SignInCard({ sites }: { sites: string[] }) {
  const { setSignInOpened, skip } = useSetup();
  const fieldId = useId();
  const [value, setValue] = useState(sites.join(", "));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const tries = useTries();
  const run = async () => {
    setBusy(true);
    setError("");
    try {
      const r = await openSignInSites(plainSites(value));
      if (r.ok) setSignInOpened(true);
      else {
        setError(r.error || "Crawler's browser could not open those sites.");
        tries.failed();
      }
    } catch (err) {
      setError(errorText(err, "Crawler's browser could not open those sites."));
      tries.failed();
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <p className={bigText} style={{ color: "var(--text-secondary)" }}>
        Crawler has its own Chrome window. Sign in there once to the sites you want it to use, like OpenTable or Amazon.
        You type your passwords yourself; Crawler never sees them.
      </p>
      <div>
        <label htmlFor={fieldId} className={labelCls}>
          Which sites?
        </label>
        <input
          id={fieldId}
          type="text"
          value={value}
          onChange={(e) => setValue(e.target.value)}
          className={inputCls}
          style={inputStyle}
          placeholder="opentable.com, amazon.com"
          autoComplete="off"
        />
      </div>
      {error && <ResultLine ok={false}>{error}</ResultLine>}
      <div className="flex gap-3 flex-wrap">
        {tries.worn ? (
          <button type="button" onClick={() => skip("sign_in")} className={primaryCls} style={primaryStyle}>
            Skip for now
          </button>
        ) : (
          <button
            type="button"
            onClick={() => void run()}
            disabled={busy || plainSites(value).length === 0}
            className={primaryCls}
            style={primaryStyle}
          >
            {busy && <Busy />}
            Open them in Crawler&apos;s browser
          </button>
        )}
        <NotNow id="sign_in" />
      </div>
    </>
  );
}

function TextsCard() {
  const [opened, setOpened] = useState(false);
  const [error, setError] = useState("");
  const show = async () => {
    setError("");
    try {
      await macPermissionAction("full_disk_access", "show");
      setOpened(true);
    } catch (err) {
      setError(errorText(err, "System Settings did not open."));
    }
  };
  return (
    <>
      <p className={bigText} style={{ color: "var(--text-secondary)" }}>
        To answer your texts, Crawler has to read the Messages app. macOS calls that <strong>Full Disk Access</strong>.
        Crawler only opens your Messages, read-only, and nothing else.
      </p>
      <p className={bigText} style={{ color: "var(--text-secondary)" }}>
        In System Settings, open <strong>Privacy &amp; Security → Full Disk Access</strong> and switch on{" "}
        <strong>Crawler AI</strong> (press + to add it if it isn&apos;t listed).
      </p>
      {error && <ResultLine ok={false}>{error}</ResultLine>}
      <div className="flex gap-3 flex-wrap">
        <button type="button" onClick={() => void show()} className={primaryCls} style={primaryStyle}>
          Show me where
        </button>
        <NotNow id="texts" />
      </div>
      {opened && <RestartButton why="Switched it on? Crawler needs a quick restart to read Messages." />}
    </>
  );
}

function UseBrowserCard() {
  const { facts, refresh } = useSetup();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const cap = facts.useBrowser;
  if (!cap) return null;
  const turnOn = async () => {
    setBusy(true);
    setError("");
    try {
      await updateCapabilities({ [cap.key]: true });
      refresh();
    } catch (err) {
      setError(errorText(err, "That switch could not be turned on."));
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <p className={bigText} style={{ color: "var(--text-secondary)" }}>
        {cap.description}
      </p>
      {error && <ResultLine ok={false}>{error}</ResultLine>}
      <div className="flex gap-3 flex-wrap">
        <button type="button" onClick={() => void turnOn()} disabled={busy} className={primaryCls} style={primaryStyle}>
          {busy && <Busy />}
          Turn on
        </button>
        <NotNow id="use_browser" />
      </div>
    </>
  );
}

/** One step card, drawn by code. Ticked only by the polled state. */
export function SetupCard({ card }: { card: ProposedCard }) {
  const ctx = useSetup();
  if (!shown(card.id, ctx.facts)) return null;
  const done = isDone(card.id, ctx);
  const skipped = ctx.skipped.includes(card.id);
  let body;
  if (done) body = <ResultLine ok>{DONE[card.id]}</ResultLine>;
  else if (skipped)
    body = (
      <p className="text-sm" style={{ color: "var(--text-muted)" }}>
        Skipped for now. You can do this later in Settings.
      </p>
    );
  else if (card.id === "google") body = <GoogleCard />;
  else if (card.id === "watch_email") body = <WatchEmailCard />;
  else if (card.id === "test_email") body = <TestEmailCard />;
  else if (card.id === "sign_in") body = <SignInCard sites={card.sites} />;
  else if (card.id === "texts") body = <TextsCard />;
  else body = <UseBrowserCard />;
  return (
    <section
      aria-label={TITLES[card.id]}
      className="rounded-[12px] p-4 mt-3 flex flex-col gap-3"
      style={cardStyle}
      data-card={card.id}
    >
      <h3 className="text-base font-semibold">{TITLES[card.id]}</h3>
      {body}
      {/* A card the AI offered when Google is not even set up still has a way past it. */}
      {!done && !skipped && card.id === "google" && (
        <div>
          <NotNow id="google" />
        </div>
      )}
    </section>
  );
}

/** Crawler's reply: its words, then the cards it proposed. */
function SetupReply({ content }: { content: string }) {
  const { text, cards } = parseReply(content);
  return (
    <>
      {text && <MarkdownMessage content={text} />}
      {cards.map((c) => (
        <SetupCard key={c.id} card={c} />
      ))}
    </>
  );
}

// ---------------------------------------------------------------- checklist

function Mark({ state }: { state: "done" | "skipped" | "todo" }) {
  if (state === "done") return <CheckCircle2 className="w-5 h-5 shrink-0" style={{ color: "var(--accent-success)" }} aria-hidden />;
  if (state === "skipped") return <MinusCircle className="w-5 h-5 shrink-0" style={{ color: "var(--text-muted)" }} aria-hidden />;
  return <Circle className="w-5 h-5 shrink-0" style={{ color: "var(--text-muted)" }} aria-hidden />;
}

const WORDS = { done: "done", skipped: "skipped", todo: "not yet" } as const;

function Row({ label, state, children }: { label: string; state: "done" | "skipped" | "todo"; children?: ReactNode }) {
  return (
    <li className="py-2.5" style={{ borderTop: "1px solid var(--claw-border)" }}>
      <div className="flex items-center gap-2.5">
        <Mark state={state} />
        <span className="text-[15px] font-medium flex-1">{label}</span>
        <span className="sr-only">{WORDS[state]}</span>
      </div>
      {children}
    </li>
  );
}

function Checklist() {
  const ctx = useSetup();
  const { facts } = ctx;
  const [open, setOpen] = useState<CardId | null>(null);
  const stateOf = (id: CardId) => (isDone(id, ctx) ? "done" : ctx.skipped.includes(id) ? "skipped" : "todo");
  return (
    <div>
      <h3 className="text-sm font-semibold mb-1">Checklist</h3>
      <p className="text-xs mb-2" style={{ color: "var(--text-muted)" }}>
        Ticks itself when Crawler sees it working.
      </p>
      {!facts.loaded ? (
        <p role="status" className="text-sm" style={{ color: "var(--text-muted)" }}>
          Checking…
        </p>
      ) : (
        <ul aria-label="Setup checklist">
          <Row label="Claude key" state={facts.claudeKey ? "done" : "todo"} />
          {facts.mac?.mac !== false && <Row label="See and use your screen" state={macReady(facts.mac) ? "done" : "todo"} />}
          {CARD_IDS.filter((id) => shown(id, facts)).map((id) => {
            const state = stateOf(id);
            return (
              <Row key={id} label={TITLES[id]} state={state}>
                {state === "todo" && (
                  <button
                    type="button"
                    onClick={() => setOpen(open === id ? null : id)}
                    aria-expanded={open === id}
                    className="mt-1 ml-7 text-sm font-semibold underline underline-offset-2"
                    style={{ color: "var(--accent-primary)" }}
                  >
                    {open === id ? "Hide" : "Do this"}
                  </button>
                )}
                {open === id && state === "todo" && <SetupCard card={{ id, sites: [] }} />}
              </Row>
            );
          })}
        </ul>
      )}
    </div>
  );
}

// ---------------------------------------------------------------- the screen

export default function SetupChat() {
  const { facts, refresh } = useFacts();
  const [skipped, setSkipped] = useState<CardId[]>([]);
  const [signInOpened, setSignInOpened] = useState(false);
  const value: SetupContextValue = {
    facts,
    refresh,
    skipped,
    skip: (id) => setSkipped((prev) => (prev.includes(id) ? prev : [...prev, id])),
    signInOpened,
    setSignInOpened,
  };
  const [setupMode] = useState(() => ({
    ask: KICKOFF,
    renderReply: (content: string) => <SetupReply content={content} />,
  }));
  return (
    <SetupContext.Provider value={value}>
      <div className="grid gap-4 lg:grid-cols-[300px_minmax(0,1fr)]">
        <aside className="rounded-[14px] p-4 self-start" style={cardStyle}>
          <Checklist />
        </aside>
        {/* The chat fills the window below the setup header (Chat's chat-shell height). */}
        <div style={{ "--app-chrome": "250px" } as CSSProperties}>
          <Chat setup={setupMode} />
        </div>
      </div>
    </SetupContext.Provider>
  );
}
