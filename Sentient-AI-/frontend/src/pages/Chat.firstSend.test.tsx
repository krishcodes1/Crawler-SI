/**
 * Tests for the chat page with no conversation open: the input is enabled, an empty account sees
 * example tasks, and the first send (typed or an example) creates the conversation and streams
 * into it.
 *
 * Why it exists: the input used to be disabled until New Chat was pressed, a dead end on the
 * first screen. These prove the first send opens its own thread without the thread loader
 * blanking the turn or aborting its stream.
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Conversation, User } from "@/types";

vi.mock("@/services/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/services/api")>()),
  createConversation: vi.fn(),
  getConversation: vi.fn(),
  getConversations: vi.fn(),
  getMe: vi.fn(),
  getPendingApprovals: vi.fn(async () => []),
  streamMessage: vi.fn(),
  updateConversation: vi.fn(async () => ({})),
}));

import Chat from "@/pages/Chat";
import { askInChat, pendingChatAsk } from "@/services/chatAsk";
import {
  createConversation,
  getConversation,
  getConversations,
  getMe,
  streamMessage,
  updateConversation,
} from "@/services/api";

const ME = { id: "u1", email: "student@example.com", name: "Student" } as unknown as User;
let finishTurn: () => void = () => {};

const FRESH: Conversation = {
  id: "fresh",
  user_id: "u1",
  title: "New Conversation",
  created_at: "2026-12-16T12:00:00Z",
  updated_at: "2026-12-16T12:00:00Z",
};

describe("Chat with no conversation open", () => {
  beforeEach(() => {
    sessionStorage.clear();
    Element.prototype.scrollIntoView = vi.fn();
    vi.mocked(getMe).mockResolvedValue(ME);
    vi.mocked(getConversations).mockResolvedValue([]);
    vi.mocked(createConversation).mockResolvedValue(FRESH);
    // The stream stays open: a load of the new thread would abort it or blank its bubbles.
    vi.mocked(streamMessage).mockImplementation(
      (_conv, _content, handlers, signal) =>
        new Promise<void>((resolve, reject) => {
          finishTurn = resolve;
          signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
          handlers.onContentDelta?.("On it.");
        }),
    );
  });

  it("creates the conversation on the first send and streams the turn into it", async () => {
    render(<Chat />);
    const box = await screen.findByRole("textbox", { name: "Message" });
    await waitFor(() => expect(box).not.toBeDisabled());
    expect(box).toHaveAttribute("placeholder", "What should I do?");

    fireEvent.change(box, { target: { value: "find the office hours" } });
    fireEvent.keyDown(box, { key: "Enter" });

    await waitFor(() => expect(streamMessage).toHaveBeenCalledTimes(1));
    expect(createConversation).toHaveBeenCalledTimes(1);
    const [conversationId, content, , signal] = vi.mocked(streamMessage).mock.calls[0];
    expect(conversationId).toBe("fresh");
    expect(content).toBe("find the office hours");
    expect(await screen.findByText("On it.")).toBeInTheDocument();
    expect(screen.getByText("find the office hours")).toBeInTheDocument();
    expect(getConversation).not.toHaveBeenCalled();
    expect(signal?.aborted).toBe(false);

    await act(async () => finishTurn());
    // The new thread gets its title from the first message, as one made with New Chat does.
    expect(updateConversation).toHaveBeenCalledWith("fresh", { title: "find the office hours" });
  });

  it("offers example tasks that send on click", async () => {
    render(<Chat />);
    const example = await screen.findByRole("button", { name: "What's due this week in my classes?" });

    await userEvent.click(example);

    await waitFor(() => expect(streamMessage).toHaveBeenCalledTimes(1));
    expect(vi.mocked(streamMessage).mock.calls[0].slice(0, 2)).toEqual([
      "fresh",
      "What's due this week in my classes?",
    ]);
    expect(screen.queryByRole("button", { name: "What's due this week in my classes?" })).toBeNull();
  });

  it("sends a task another page handed over once, on a new thread", async () => {
    const ask = "Get my VirusTotal API key from virustotal.com in Chrome and save it.";
    askInChat(ask);
    vi.mocked(getConversations).mockResolvedValue([{ ...FRESH, id: "older", title: "Older chat" }]);
    render(<Chat />);

    await waitFor(() => expect(streamMessage).toHaveBeenCalledTimes(1));
    expect(vi.mocked(streamMessage).mock.calls[0].slice(0, 2)).toEqual(["fresh", ask]);
    expect(createConversation).toHaveBeenCalledTimes(1);
    // The older thread is never opened under it, and the task is not sent again.
    expect(getConversation).not.toHaveBeenCalled();
    expect(pendingChatAsk()).toBeNull();
    await act(async () => finishTurn());
    expect(streamMessage).toHaveBeenCalledTimes(1);
  });
});
