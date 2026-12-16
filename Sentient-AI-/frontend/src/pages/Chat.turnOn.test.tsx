/**
 * Tests for the chat's "Turn on <switch>" offer: when the last reply says a switched-off
 * capability is off (its own when_denied line), the owner can turn it on after confirming, then
 * resend the request with Try again. Nobody else is offered it.
 *
 * Why it exists: "turn it on in Settings → Permissions" was a trip away from the task. These prove
 * the switch flipped is the server's capability key (never words from the reply), behind a
 * confirmation, and that Try again resends the same request.
 */

import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { CapabilityStatus, Conversation, User } from "@/types";
import type { StreamHandlers } from "@/services/api";

vi.mock("@/services/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/services/api")>()),
  getCapabilities: vi.fn(),
  getConversation: vi.fn(),
  getConversations: vi.fn(),
  getMe: vi.fn(),
  getPendingApprovals: vi.fn(async () => []),
  streamMessage: vi.fn(),
  updateCapabilities: vi.fn(async () => []),
  updateConversation: vi.fn(async () => ({})),
}));

import Chat from "@/pages/Chat";
import {
  getCapabilities,
  getConversation,
  getConversations,
  getMe,
  streamMessage,
  updateCapabilities,
} from "@/services/api";

const CONV: Conversation = {
  id: "c1",
  user_id: "u1",
  title: "Dinner",
  created_at: "2026-12-16T12:00:00Z",
  updated_at: "2026-12-16T12:00:00Z",
};
const OFF = "Browser control is turned off. You can turn it on in Settings → Permissions.";
const BROWSER = {
  key: "browser_control",
  label: "Control a browser",
  description: "Open websites in Crawler's own browser.",
  risk: "high",
  enabled: false,
  when_denied: OFF,
} as CapabilityStatus;
const ASK = "book a table for 2 tomorrow at 7";

function user(isAdmin: boolean): User {
  return { id: "u1", email: "owner@example.com", name: "Owner", is_admin: isAdmin } as User;
}

/** Sends ASK and answers it with the switch-off sentence. */
async function askAndGetRefused() {
  vi.mocked(streamMessage).mockImplementationOnce(async (_c, _t, handlers: StreamHandlers) => {
    handlers.onContentDelta?.(OFF);
    handlers.onDone?.({ content: OFF, tool_calls: [] });
  });
  const box = await screen.findByRole("textbox", { name: "Message" });
  await waitFor(() => expect(box).not.toBeDisabled());
  fireEvent.change(box, { target: { value: ASK } });
  fireEvent.keyDown(box, { key: "Enter" });
  await screen.findByText(OFF);
}

describe("Turning a switch on from the chat", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    vi.mocked(getConversations).mockResolvedValue([CONV]);
    vi.mocked(getConversation).mockResolvedValue({ ...CONV, messages: [] });
    vi.mocked(getCapabilities).mockResolvedValue([BROWSER, { ...BROWSER, key: "screen", enabled: true }]);
  });

  it("offers the owner the switch the reply names, turns it on after confirming, and retries", async () => {
    vi.mocked(getMe).mockResolvedValue(user(true));
    render(<Chat />);
    await askAndGetRefused();

    await userEvent.click(await screen.findByRole("button", { name: "Turn on Control a browser" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Open websites in Crawler's own browser.");
    await userEvent.click(within(dialog).getByRole("button", { name: "Turn on" }));

    expect(updateCapabilities).toHaveBeenCalledWith({ browser_control: true });
    expect(await screen.findByText("Control a browser is on.")).toBeInTheDocument();

    vi.mocked(streamMessage).mockImplementationOnce(async () => {});
    await act(async () => {
      await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    });
    expect(streamMessage).toHaveBeenCalledTimes(2);
    expect(vi.mocked(streamMessage).mock.calls[1].slice(0, 2)).toEqual(["c1", ASK]);
  });

  it("offers nothing to an account that is not the owner", async () => {
    vi.mocked(getMe).mockResolvedValue(user(false));
    render(<Chat />);
    await askAndGetRefused();

    expect(getCapabilities).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /^Turn on/ })).not.toBeInTheDocument();
  });
});
