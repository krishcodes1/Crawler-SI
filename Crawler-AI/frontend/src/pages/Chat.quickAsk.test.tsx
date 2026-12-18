/**
 * Tests for the chat page in the desktop app's Quick Ask panel (/chat?compact=1): it opens on a
 * new thread rather than the latest one, focuses the input, and a suggestion chip is sent as an
 * ordinary message of that thread.
 *
 * Why it exists: Quick Ask is the same Chat page, so these prove the compact wiring (new thread,
 * chip → the normal send path with its streaming and approval cards) and nothing else.
 */

import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Conversation, User } from "@/types";

vi.mock("@/services/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/services/api")>()),
  createConversation: vi.fn(),
  getConversation: vi.fn(),
  getConversations: vi.fn(),
  getMe: vi.fn(),
  getPendingApprovals: vi.fn(async () => []),
  getSuggestions: vi.fn(),
  streamMessage: vi.fn(async () => {}),
  updateConversation: vi.fn(async () => ({})),
}));

import Chat from "@/pages/Chat";
import {
  createConversation,
  getConversation,
  getConversations,
  getMe,
  getSuggestions,
  streamMessage,
} from "@/services/api";

const ME = { id: "u1", email: "student@example.com", name: "Student" } as unknown as User;

function conv(id: string, title: string): Conversation {
  return {
    id,
    user_id: "u1",
    title,
    created_at: "2026-12-15T12:00:00Z",
    updated_at: "2026-12-15T12:00:00Z",
  };
}

describe("Chat in the Quick Ask panel", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    window.history.pushState({}, "", "/chat?compact=1");
    vi.mocked(getMe).mockResolvedValue(ME);
    vi.mocked(getConversations).mockResolvedValue([conv("old", "Yesterday's errands")]);
    vi.mocked(createConversation).mockResolvedValue(conv("fresh", "New Conversation"));
    vi.mocked(getConversation).mockImplementation(async (id) => ({ ...conv(id, "x"), messages: [] }));
    vi.mocked(getSuggestions).mockResolvedValue({
      suggestions: ["Add this to my calendar", "Draft a reply"],
      app: "Mail",
      reason: null,
    });
  });

  afterEach(() => window.history.pushState({}, "", "/"));

  it("opens a new thread with the input focused and sends a picked chip in it", async () => {
    render(<Chat />);

    const box = await screen.findByRole("textbox", { name: "Message" });
    await waitFor(() => expect(box).toHaveFocus());
    expect(createConversation).toHaveBeenCalledTimes(1);
    expect(getConversation).toHaveBeenCalledWith("fresh");
    expect(getConversation).not.toHaveBeenCalledWith("old");

    await userEvent.click(await screen.findByRole("button", { name: "Add this to my calendar" }));

    await waitFor(() => expect(streamMessage).toHaveBeenCalledTimes(1));
    const [conversationId, content] = vi.mocked(streamMessage).mock.calls[0];
    expect(conversationId).toBe("fresh");
    expect(content).toBe("Add this to my calendar");
  });
});
