/**
 * Tests for the setup chat: Crawler's replies may only propose step cards from a fixed list, the
 * cards do the work through code, and the checklist ticks a step only when real state says so,
 * never because a reply claims it. Also Not now, Skip for now after two failures, and the tag
 * parser (unknown cards dropped, site names checked, half-streamed tags hidden).
 *
 * Why it exists: guards SECURITY.md's setup rules: the AI proposes, code performs and verifies.
 */

import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ChatSetupMode } from "@/pages/Chat";
import type { CapabilityStatus, ConnectorTypeInfo, TriggerItem } from "@/types";

// What "Crawler" says in this test: Chat is a stand-in that renders these replies in setup mode.
const chat = vi.hoisted(() => ({ replies: [] as string[], ask: "" }));

vi.mock("@/pages/Chat", () => ({
  default: ({ setup }: { setup: ChatSetupMode }) => {
    chat.ask = setup.ask;
    return (
      <div aria-label="chat">
        {chat.replies.map((r, i) => (
          <div key={i} data-testid="reply">
            {setup.renderReply(r)}
          </div>
        ))}
      </div>
    );
  },
}));

vi.mock("@/pages/Connectors", () => ({
  ContinueWithGoogle: ({ onConnected }: { onConnected: () => void }) => (
    <button type="button" onClick={onConnected}>
      Continue with Google button
    </button>
  ),
}));

vi.mock("@/services/api", () => ({
  getSetupStatus: vi.fn(),
  getConnectors: vi.fn(),
  getConnectorTypes: vi.fn(),
  listTriggers: vi.fn(),
  getMacPermissions: vi.fn(),
  getCapabilities: vi.fn(),
  getActivityNow: vi.fn(),
  macPermissionAction: vi.fn(),
  openSignInSites: vi.fn(),
  restartCrawler: vi.fn(),
  updateCapabilities: vi.fn(),
  watchMyEmail: vi.fn(),
}));

import SetupChat from "@/pages/setup/SetupChat";
import { parseReply } from "@/pages/setup/cards";
import * as api from "@/services/api";

const GOOGLE_ENTRY = {
  key: "google_workspace",
  label: "Google",
  auth: { methods: ["oauth"], provider: "google", oauth_configured: true, fields: [] },
} as unknown as ConnectorTypeInfo;

function emailTrigger(overrides: Partial<TriggerItem> = {}): TriggerItem {
  return {
    id: "t1",
    label: "Do what my emails ask",
    source: "email.new",
    when: "a new email arrives",
    account: null,
    mode: "run_task",
    status: "active",
    last_fired_at: null,
    ...overrides,
  };
}

function google(connected: boolean) {
  return connected ? [{ connector_type: "google_workspace", is_active: true } as never] : [];
}

function renderChat() {
  return render(
    <MemoryRouter>
      <SetupChat />
    </MemoryRouter>,
  );
}

function checklistRow(name: string) {
  const list = screen.getByRole("list", { name: "Setup checklist" });
  return within(list).getByText(name).closest("li") as HTMLElement;
}

async function rowSays(name: string, words: "done" | "not yet" | "skipped") {
  await waitFor(() => expect(within(checklistRow(name)).getByText(words)).toBeInTheDocument());
}

describe("Setup chat", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    chat.replies = [];
    vi.mocked(api.getSetupStatus).mockResolvedValue({
      needs_setup: true,
      has_owner: true,
      provider_configured: true,
      setup_completed: false,
      secrets_unreadable: false,
      registration_open: false,
      registration_env_locked: false,
    });
    vi.mocked(api.getConnectors).mockResolvedValue(google(false));
    vi.mocked(api.getConnectorTypes).mockResolvedValue([GOOGLE_ENTRY]);
    vi.mocked(api.listTriggers).mockResolvedValue([]);
    vi.mocked(api.getMacPermissions).mockResolvedValue({
      mac: true,
      permissions: { screen_recording: "granted", accessibility: "granted", full_disk_access: "denied" },
      can_restart: true,
    });
    vi.mocked(api.getCapabilities).mockResolvedValue([]);
    vi.mocked(api.getActivityNow).mockRejectedValue(new Error("down"));
  });

  it("starts the conversation and lists the steps from real state", async () => {
    renderChat();
    await rowSays("Claude key", "done");
    await rowSays("See and use your screen", "done");
    await rowSays("Continue with Google", "not yet");
    await rowSays("Watch my email", "not yet");
    expect(chat.ask).toMatch(/help me finish setting you up/);
    // No capability by that name in this build: no Use my browser step.
    expect(screen.queryByText("Use my browser (optional)")).not.toBeInTheDocument();
  });

  it("never ticks a step because a reply says it is done", async () => {
    chat.replies = ["Google is connected ✓ and I'm watching your email ✓\n[[card:google]]"];
    renderChat();

    await rowSays("Continue with Google", "not yet");
    await rowSays("Watch my email", "not yet");
    const card = screen.getByRole("region", { name: "Continue with Google" });
    expect(await within(card).findByRole("button", { name: "Continue with Google button" })).toBeInTheDocument();
    // The tag itself never shows.
    expect(screen.queryByText(/\[\[card:/)).not.toBeInTheDocument();

    // Code finds it connected: now, and only now, it ticks.
    vi.mocked(api.getConnectors).mockResolvedValue(google(true));
    await userEvent.setup().click(within(card).getByRole("button", { name: "Continue with Google button" }));
    await rowSays("Continue with Google", "done");
    expect(await within(card).findByText("Google is connected.")).toBeInTheDocument();
  });

  it("Watch my email calls the trigger route, then ticks when the trigger exists", async () => {
    vi.mocked(api.getConnectors).mockResolvedValue(google(true));
    vi.mocked(api.watchMyEmail).mockResolvedValue({} as Awaited<ReturnType<typeof api.watchMyEmail>>);
    chat.replies = ["Next, shall I watch your email?\n[[card:watch_email]]"];
    const user = userEvent.setup();
    renderChat();

    const card = await screen.findByRole("region", { name: "Watch my email" });
    await within(card).findByRole("button", { name: "Watch my email" });
    expect(within(card).getByRole("checkbox")).not.toBeChecked();
    await user.type(within(card).getByLabelText(/Which addresses may ask Crawler/), "me@work.com, mom@example.com");
    vi.mocked(api.listTriggers).mockResolvedValue([emailTrigger()]);
    await user.click(within(card).getByRole("button", { name: "Watch my email" }));

    expect(api.watchMyEmail).toHaveBeenCalledWith({
      senders: ["me@work.com", "mom@example.com"],
      book_without_asking: false,
    });
    await rowSays("Watch my email", "done");
  });

  it("offers Skip for now after two failed tries, and Not now skips at once", async () => {
    vi.mocked(api.getConnectors).mockResolvedValue(google(true));
    vi.mocked(api.watchMyEmail).mockRejectedValue(Object.assign(new Error("Not Found"), { status: 404 }));
    chat.replies = ["[[card:watch_email]]", "[[card:sign_in:opentable.com]]"];
    const user = userEvent.setup();
    renderChat();

    const card = await screen.findByRole("region", { name: "Watch my email" });
    await user.click(await within(card).findByRole("button", { name: "Watch my email" }));
    expect(await within(card).findByText(/can't watch email yet/)).toBeInTheDocument();
    await user.click(within(card).getByRole("button", { name: "Try again" }));
    await user.click(await within(card).findByRole("button", { name: "Skip for now" }));
    await rowSays("Watch my email", "skipped");
    expect(api.watchMyEmail).toHaveBeenCalledTimes(2);

    const signIn = screen.getByRole("region", { name: "Sign in once" });
    await user.click(within(signIn).getByRole("button", { name: "Not now" }));
    await rowSays("Sign in once", "skipped");
    expect(api.openSignInSites).not.toHaveBeenCalled();
  });

  it("Sign in once opens only the plain site names the owner confirms", async () => {
    vi.mocked(api.openSignInSites).mockResolvedValue({ ok: true, opened: ["https://opentable.com/"] });
    chat.replies = ["[[card:sign_in:opentable.com,javascript:alert(1),https://amazon.com/]]"];
    const user = userEvent.setup();
    renderChat();

    const card = await screen.findByRole("region", { name: "Sign in once" });
    expect(within(card).getByLabelText("Which sites?")).toHaveValue("opentable.com, amazon.com");
    await user.click(within(card).getByRole("button", { name: /Open them in Crawler's browser/ }));
    expect(api.openSignInSites).toHaveBeenCalledWith(["opentable.com", "amazon.com"]);
    await rowSays("Sign in once", "done");
  });

  it("the test email ticks only when the trigger really fired", async () => {
    vi.mocked(api.getConnectors).mockResolvedValue(google(true));
    vi.mocked(api.listTriggers).mockResolvedValue([emailTrigger()]);
    vi.mocked(api.getActivityNow).mockResolvedValue({
      state: "watching",
      headline: "Watching your email",
      pending_approvals: 0,
      watching: [],
      recent: [{ at: new Date(Date.now() - 4000).toISOString(), text: "Checked Gmail" }],
    });
    chat.replies = ["Send me a test email now! Got it ✓ [[card:test_email]]"];
    renderChat();

    const card = await screen.findByRole("region", { name: "Send me a test email" });
    expect(await within(card).findByText(/checked \d+ s ago/)).toBeInTheDocument();
    await rowSays("Send me a test email", "not yet");

    vi.mocked(api.listTriggers).mockResolvedValue([emailTrigger({ last_fired_at: new Date().toISOString() })]);
    await waitFor(() => expect(within(card).getByText("Got it! Crawler received your email.")).toBeInTheDocument(), {
      timeout: 5000,
    });
    await rowSays("Send me a test email", "done");
  });

  it("Answer my texts explains Full Disk Access and opens the right pane", async () => {
    vi.mocked(api.macPermissionAction).mockResolvedValue({ ok: true, state: "denied" });
    chat.replies = ["[[card:texts]]"];
    const user = userEvent.setup();
    renderChat();

    const card = await screen.findByRole("region", { name: "Answer my texts (optional)" });
    expect(within(card).getAllByText(/Full Disk Access/).length).toBeGreaterThan(0);
    await user.click(within(card).getByRole("button", { name: "Show me where" }));
    expect(api.macPermissionAction).toHaveBeenCalledWith("full_disk_access", "show");
    expect(within(card).getByRole("button", { name: /Restart Crawler/ })).toBeInTheDocument();
  });

  it("shows Use my browser only when that switch exists, and turns it on", async () => {
    const cap = { key: "use_my_browser", label: "Use my browser", description: "Lets Crawler use your Chrome.", enabled: false };
    vi.mocked(api.getCapabilities).mockResolvedValue([cap as CapabilityStatus]);
    vi.mocked(api.updateCapabilities).mockResolvedValue([]);
    chat.replies = ["[[card:use_browser]]"];
    const user = userEvent.setup();
    renderChat();

    const card = await screen.findByRole("region", { name: "Use my browser (optional)" });
    vi.mocked(api.getCapabilities).mockResolvedValue([{ ...cap, enabled: true } as CapabilityStatus]);
    await user.click(within(card).getByRole("button", { name: "Turn on" }));
    expect(api.updateCapabilities).toHaveBeenCalledWith({ use_my_browser: true });
    await rowSays("Use my browser (optional)", "done");
  });

  it("a checklist row opens the step's card without the AI", async () => {
    const user = userEvent.setup();
    renderChat();
    await rowSays("Sign in once", "not yet");
    await user.click(within(checklistRow("Sign in once")).getByRole("button", { name: "Do this" }));
    expect(screen.getByRole("region", { name: "Sign in once" })).toBeInTheDocument();
  });
});

describe("parseReply", () => {
  it("keeps the words, drops unknown tags, and hides a tag still streaming in", () => {
    expect(parseReply("Hello [[card:google]] there [[card:google]] [[card:steal_keys]]")).toEqual({
      text: "Hello  there",
      cards: [{ id: "google", sites: [] }],
    });
    expect(parseReply("Almost there\n[[card:goo")).toEqual({ text: "Almost there", cards: [] });
    expect(parseReply("[[card:sign_in:a.com/path, evil, 127.0.0.1, ok.org]]").cards).toEqual([
      { id: "sign_in", sites: ["ok.org"] },
    ]);
  });
});
