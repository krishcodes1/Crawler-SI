/**
 * Tests for the first-run wizard: the owner step comes first (with the Mac's name pre-filled), the
 * key screen moves on only after Claude really answered and says every failure in plain words, the
 * Mac permissions flip to checkmarks as they are granted and offer Restart, the last screen shows
 * the real limits and finishes, and anyone who finished setup (or is not the owner) never walks it
 * again. The setup chat itself is pages/setup/SetupChat.test.tsx.
 *
 * Why it exists: guards against a wizard that continues on an unproven key, ticks a permission the
 * Mac has not granted, or traps an existing user in setup.
 */

import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CapabilityStatus, SetupStatus, User } from "@/types";
import type { MacPermissions } from "@/services/api";

vi.mock("@/services/api", () => ({
  getMe: vi.fn(),
  logout: vi.fn(),
  getSetupStatus: vi.fn(),
  createOwner: vi.fn(),
  saveClaudeKey: vi.fn(),
  clearStoredSecrets: vi.fn(),
  getMacPermissions: vi.fn(),
  macPermissionAction: vi.fn(),
  restartCrawler: vi.fn(),
  getCapabilities: vi.fn(),
  getConnectors: vi.fn(),
  completeSetup: vi.fn(),
}));

// The setup chat has its own tests; here it is a stand-in.
vi.mock("@/pages/setup/SetupChat", () => ({
  default: () => <div>setup chat</div>,
  RestartButton: ({ why }: { why: string }) => <button type="button">Restart Crawler ({why})</button>,
}));

vi.mock("@/services/chatAsk", () => ({ askInChat: vi.fn() }));

import Setup from "@/pages/Setup";
import * as api from "@/services/api";
import { askInChat } from "@/services/chatAsk";
import { ThemeProvider } from "@/theme";

function status(overrides: Partial<SetupStatus> = {}): SetupStatus {
  return {
    needs_setup: true,
    has_owner: false,
    provider_configured: false,
    setup_completed: false,
    secrets_unreadable: false,
    registration_open: false,
    registration_env_locked: false,
    ...overrides,
  };
}

function account(overrides: Partial<User> = {}): User {
  return {
    id: "u1",
    email: "owner@example.com",
    name: "Owner",
    is_admin: true,
    created_at: "2026-09-23T00:00:00Z",
    default_permission_tier: "user_confirm",
    rate_limit: 60,
    ...overrides,
  };
}

function mac(screen: string, accessibility: string, isMac = true): MacPermissions {
  return {
    mac: isMac,
    permissions: {
      screen_recording: screen,
      accessibility,
      full_disk_access: "unknown",
    } as MacPermissions["permissions"],
    can_restart: true,
  };
}

function cap(key: string, enabled: boolean, settings: Record<string, number> = {}): CapabilityStatus {
  return {
    key,
    label: key,
    description: "",
    risk: "low",
    enabled,
    default_enabled: enabled,
    available: true,
    availability_reason: "",
    probe_state: "not_required",
    probe_detail: "",
    fix_url: null,
    fix_steps: [],
    effective: enabled ? "on" : "off",
    reason: "",
    can_request_access: false,
    install: null,
    install_size_hint: null,
    when_denied: "",
    tools: [],
    settings,
  } as CapabilityStatus;
}

function renderSetup() {
  return render(
    <ThemeProvider>
      <MemoryRouter initialEntries={["/setup"]}>
        <Routes>
          <Route path="/setup" element={<Setup />} />
          <Route path="/" element={<h1>Home page</h1>} />
          <Route path="/login" element={<h1>Login page</h1>} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );
}

/** userEvent.setup() installs its own clipboard; put the stub back after it. */
function userWithClipboard(clipboard: object) {
  const user = userEvent.setup();
  Object.defineProperty(navigator, "clipboard", { value: clipboard, configurable: true });
  return user;
}

/** A signed-in owner who has an account but no key yet: the key screen. */
function onKeyScreen() {
  localStorage.setItem("auth_token", "owner-token");
  vi.mocked(api.getSetupStatus).mockResolvedValue(status({ has_owner: true }));
}

/** A signed-in owner whose key works: resumes on the screen step (or the stored one). */
function pastTheKey(step?: string) {
  localStorage.setItem("auth_token", "owner-token");
  if (step) sessionStorage.setItem("crawler.setup.step", step);
  vi.mocked(api.getSetupStatus).mockResolvedValue(status({ has_owner: true, provider_configured: true }));
}

describe("Setup wizard", () => {
  const clipboard = { readText: vi.fn(), writeText: vi.fn() };

  beforeEach(() => {
    vi.resetAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    clipboard.writeText.mockResolvedValue(undefined);
    vi.mocked(api.getSetupStatus).mockResolvedValue(status({ suggested_name: "Ada Lovelace" }));
    vi.mocked(api.createOwner).mockResolvedValue({ access_token: "t", token_type: "bearer" });
    vi.mocked(api.getMe).mockResolvedValue(account());
    vi.mocked(api.getMacPermissions).mockResolvedValue(mac("denied", "denied"));
    vi.mocked(api.macPermissionAction).mockResolvedValue({ ok: true, state: "denied" });
    vi.mocked(api.getCapabilities).mockResolvedValue([
      cap("daily_spend_cap", true, { daily_limit_cents: 500 }),
      cap("purchases", false, { per_purchase_cap_usd: 25, per_day_cap_usd: 50 }),
    ]);
    vi.mocked(api.getConnectors).mockResolvedValue([]);
    vi.mocked(api.completeSetup).mockResolvedValue(undefined);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  // ------------------------------------------------------------ 1. hello

  it("says hello, pre-fills the Mac's name and creates the owner on Get started", async () => {
    const user = userEvent.setup();
    renderSetup();

    expect(await screen.findByRole("heading", { name: "Hi, I'm Crawler." })).toBeInTheDocument();
    expect(screen.getByLabelText("Your name")).toHaveValue("Ada Lovelace");
    // The name is filled in, so the first empty field has focus.
    await waitFor(() => expect(screen.getByLabelText(/Your email/)).toHaveFocus());
    await user.type(screen.getByLabelText(/Your email/), "ada@example.com");
    const password = screen.getByLabelText(/Make up a password/);
    await user.type(password, "correct-horse-9");
    expect(password).toHaveAttribute("type", "password");
    await user.click(screen.getByRole("button", { name: "Show" }));
    expect(password).toHaveAttribute("type", "text");
    await user.click(screen.getByRole("button", { name: /Get started/ }));

    expect(api.createOwner).toHaveBeenCalledWith({
      name: "Ada Lovelace",
      email: "ada@example.com",
      password: "correct-horse-9",
    });
    expect(await screen.findByRole("heading", { name: "Connect Crawler's brain" })).toBeInTheDocument();
    expect(screen.getByText("Step 1 of 3")).toBeInTheDocument();
  });

  it("shows the owner-step error and stays put when the account cannot be created", async () => {
    vi.mocked(api.createOwner).mockRejectedValue(new Error("An owner account already exists."));
    const user = userEvent.setup();
    renderSetup();

    await screen.findByRole("heading", { name: "Hi, I'm Crawler." });
    await user.type(screen.getByLabelText(/Your email/), "ada@example.com");
    await user.type(screen.getByLabelText(/Make up a password/), "correct-horse-9");
    await user.click(screen.getByRole("button", { name: /Get started/ }));

    expect(await screen.findByRole("alert")).toHaveTextContent("An owner account already exists.");
    expect(screen.getByRole("heading", { name: "Hi, I'm Crawler." })).toBeInTheDocument();
  });

  // ------------------------------------------------------------ 2. the key

  it("pastes the key from the clipboard, waits for Claude's answer, then shows only the last 4", async () => {
    onKeyScreen();
    clipboard.readText.mockResolvedValue("  sk-ant-api03-secret-WXYZ \n");
    let answer!: (v: api.ClaudeKeyResult) => void;
    vi.mocked(api.saveClaudeKey).mockImplementation(() => new Promise((r) => (answer = r)));
    const user = userWithClipboard(clipboard);
    renderSetup();

    await screen.findByRole("heading", { name: "Connect Crawler's brain" });
    expect(screen.getByRole("link", { name: /Get my Claude key/ })).toHaveAttribute(
      "href",
      "https://platform.claude.com/keys/api-keys",
    );
    // No way on before Claude has answered.
    expect(screen.queryByRole("button", { name: /Continue/ })).not.toBeInTheDocument();
    // The clipboard is read on the click, not before.
    expect(clipboard.readText).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Paste key" }));

    expect(api.saveClaudeKey).toHaveBeenCalledWith("sk-ant-api03-secret-WXYZ");
    expect(await screen.findByText("Checking your key with Claude…")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Continue/ })).not.toBeInTheDocument();

    await act(async () => answer({ ok: true, last4: "WXYZ" }));
    expect(await screen.findByText("Connected. Key ending in …WXYZ")).toBeInTheDocument();
    expect(screen.queryByText(/sk-ant-api03-secret/)).not.toBeInTheDocument();
    expect(clipboard.writeText).toHaveBeenCalledWith("");

    await user.click(screen.getByRole("button", { name: /Continue/ }));
    expect(await screen.findByRole("heading", { name: "Let Crawler see and use your screen" })).toBeInTheDocument();
  });

  it.each([
    ["bad_key", "That key doesn't look right. Copy it again from the Claude page and paste it here."],
    ["no_credit", "Your Claude account has no credit yet. Add credit on the Claude page (Billing), then try again."],
    ["limit", "Your Claude account hit a limit: too many tries, or the spending limit on the account."],
  ])("says a %s key's problem in plain words and stays", async (code, words) => {
    onKeyScreen();
    vi.mocked(api.saveClaudeKey).mockResolvedValue({ ok: false, code, error: words });
    const user = userEvent.setup();
    renderSetup();

    // Typing must wait for the step to focus its heading, or the late focus steals the keys.
    const heading = await screen.findByRole("heading", { name: "Connect Crawler's brain" });
    await waitFor(() => expect(heading).toHaveFocus());
    await user.type(screen.getByLabelText("Or paste it here"), "sk-ant-api03-whatever");
    await user.click(screen.getByRole("button", { name: "Connect" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(words);
    expect(screen.queryByRole("button", { name: /Continue/ })).not.toBeInTheDocument();
    const addCredit = screen.queryByRole("link", { name: /Add credit/ });
    expect(!!addCredit).toBe(code === "no_credit");
  });

  it("says what to do when the clipboard cannot be read", async () => {
    onKeyScreen();
    clipboard.readText.mockRejectedValue(new Error("denied"));
    const user = userWithClipboard(clipboard);
    renderSetup();

    await user.click(await screen.findByRole("button", { name: "Paste key" }));
    expect(await screen.findByText(/press ⌘V instead/)).toBeInTheDocument();
    expect(api.saveClaudeKey).not.toHaveBeenCalled();
  });

  // ------------------------------------------------------------ 3. the screen

  it("flips each permission to a checkmark as the Mac grants it, and offers Restart", async () => {
    pastTheKey();
    const user = userEvent.setup();
    renderSetup();

    expect(await screen.findByRole("heading", { name: "Let Crawler see and use your screen" })).toBeInTheDocument();
    expect(await screen.findAllByText("Not on yet")).toHaveLength(2);
    expect(screen.getByRole("button", { name: "Skip for now" })).toBeInTheDocument();
    expect(screen.getByText(/About once a month your Mac asks again/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Turn on Screen Recording" }));
    expect(api.macPermissionAction).toHaveBeenCalledWith("screen_recording", "request");
    await user.click(screen.getByRole("button", { name: "Show me where to turn on Accessibility" }));
    expect(api.macPermissionAction).toHaveBeenCalledWith("accessibility", "show");
    expect(screen.getByRole("button", { name: /Restart Crawler/ })).toBeInTheDocument();

    // The owner switches both on; the next poll (every 1.5 s) sees it.
    vi.mocked(api.getMacPermissions).mockResolvedValue(mac("granted", "granted"));
    await waitFor(() => expect(screen.getAllByText("On")).toHaveLength(2), { timeout: 3000 });
    await user.click(screen.getByRole("button", { name: /Continue/ }));
    expect(await screen.findByText("setup chat")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Crawler is setting itself up" })).toBeInTheDocument();
  });

  it("skips the screen step off a Mac", async () => {
    pastTheKey();
    vi.mocked(api.getMacPermissions).mockResolvedValue(mac("unknown", "unknown", false));
    renderSetup();
    expect(await screen.findByText(/only for Macs/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Continue/ })).toBeInTheDocument();
  });

  // ------------------------------------------------------------ 4 + 5

  it("resumes on the setup chat after a restart and finishes with tomorrow's calendar", async () => {
    pastTheKey("chat");
    vi.mocked(api.getConnectors).mockResolvedValue([
      { connector_type: "google_workspace", is_active: true } as never,
    ]);
    const assign = vi.fn();
    vi.spyOn(window, "location", "get").mockReturnValue({ ...window.location, assign } as Location);
    const user = userEvent.setup();
    renderSetup();

    expect(await screen.findByText("setup chat")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /I'm done/ }));

    expect(await screen.findByRole("heading", { name: "You're set" })).toBeInTheDocument();
    expect(await screen.findByText(/Crawler spends at most \$5 a day on AI/)).toBeInTheDocument();
    expect(screen.getByText("Buying things is off: Crawler can't buy anything.")).toBeInTheDocument();
    expect(screen.getByText("To stop Crawler at any time")).toBeInTheDocument();

    await user.click(await screen.findByRole("button", { name: /Show me tomorrow's calendar/ }));
    expect(api.completeSetup).toHaveBeenCalledWith({ allow_registration: false });
    expect(askInChat).toHaveBeenCalledWith("What's on my calendar tomorrow?");
    await waitFor(() => expect(assign).toHaveBeenCalledWith("/chat"));
  });

  it("finishes without a first task when Google is not connected", async () => {
    pastTheKey("done");
    const assign = vi.fn();
    vi.spyOn(window, "location", "get").mockReturnValue({ ...window.location, assign } as Location);
    const user = userEvent.setup();
    renderSetup();

    await user.click(await screen.findByRole("button", { name: /Start using Crawler/ }));
    expect(askInChat).not.toHaveBeenCalled();
    await waitFor(() => expect(assign).toHaveBeenCalledWith("/"));
  });

  // ------------------------------------------------------------ who walks it

  it("never sends someone who finished setup through it again", async () => {
    localStorage.setItem("auth_token", "owner-token");
    vi.mocked(api.getSetupStatus).mockResolvedValue(
      status({ needs_setup: false, has_owner: true, provider_configured: true, setup_completed: true }),
    );
    renderSetup();
    expect(await screen.findByRole("heading", { name: "Home page" })).toBeInTheDocument();
  });

  it("sends an existing owner without a session to sign in", async () => {
    vi.mocked(api.getSetupStatus).mockResolvedValue(status({ has_owner: true }));
    renderSetup();
    expect(await screen.findByRole("heading", { name: "Sign in to finish setup" })).toBeInTheDocument();
  });

  it("tells a signed-in non-owner that setup is in progress", async () => {
    onKeyScreen();
    vi.mocked(api.getMe).mockResolvedValue(account({ is_admin: false }));
    renderSetup();
    expect(await screen.findByRole("heading", { name: "Setup is in progress" })).toBeInTheDocument();
    expect(api.saveClaudeKey).not.toHaveBeenCalled();
  });
});
