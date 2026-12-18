/**
 * Tests for the Crawler buddy page (/buddy and its hover card /buddy?peek=1): each state shows its
 * worm animation and one-line headline, the card lists Watching and Recent, and a signed-out or
 * unreachable Crawler says so instead of going blank.
 *
 * Why it exists: the buddy is how the owner tells Crawler is alive; a wrong or empty line is the
 * exact "left in the dark" it is there to end.
 */

import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import type { ActivityNow, ActivityState } from "@/types";

vi.mock("@/services/api", () => ({ getActivityNow: vi.fn(), checkTriggerNow: vi.fn() }));

import Buddy from "@/pages/Buddy";
import { checkTriggerNow, getActivityNow } from "@/services/api";

function now(state: ActivityState, headline: string, extra: Partial<ActivityNow> = {}): ActivityNow {
  return { state, headline, pending_approvals: 0, watching: [], recent: [], ...extra };
}

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Buddy />
    </MemoryRouter>,
  );
}

describe("Buddy", () => {
  it.each([
    ["working", "Searching the web…", "Working", "Searching the web…"],
    ["waiting_for_you", "Waiting for your OK to send an email", "Needs your OK", "Send an email"],
    ["watching", 'Watching: Gmail "Dinner" every 5 min', "Watching", 'Gmail "Dinner" every 5 min'],
    ["idle", "Nothing to do. Ask me anything.", "Ready", "Nothing to do. Ask me anything."],
    ["paused", "Stopped, as you asked", "Paused", "Stopped, as you asked"],
  ] as const)("shows %s with its animation and headline", async (state, headline, label, line) => {
    vi.mocked(getActivityNow).mockResolvedValue(
      now(state, headline, { pending_approvals: state === "waiting_for_you" ? 1 : 0 }),
    );
    const { container } = renderAt("/buddy");
    expect(await screen.findByText(line)).toBeInTheDocument();
    expect(screen.getByText(label)).toBeInTheDocument();
    expect(container.querySelector("svg.worm")).toHaveClass(`worm--${state}`);
  });

  it("badges the count waiting for an OK and links to it", async () => {
    vi.mocked(getActivityNow).mockResolvedValue(
      now("waiting_for_you", "Waiting for your OK on 2 things", { pending_approvals: 2 }),
    );
    const { unmount } = renderAt("/buddy");
    expect(await screen.findByLabelText("2 waiting for your OK")).toHaveTextContent("2");
    expect(screen.getByText("2 requests are waiting")).toBeInTheDocument();
    // The worm drags; the card holds the link.
    expect(screen.queryByRole("link")).toBeNull();
    unmount();
    renderAt("/buddy?peek=1");
    expect((await screen.findAllByRole("link"))[0]).toHaveAttribute("href", "/activity");
  });

  it("lists what Crawler watches and did in the hover card", async () => {
    vi.mocked(getActivityNow).mockResolvedValue(
      now("watching", 'Watching: Gmail "Dinner" every 5 min', {
        watching: [{ text: 'Gmail "Dinner"', every: "every 5 min", next_at: null }],
        recent: [{ at: "2026-12-16T10:00:00Z", text: 'Checked your email for "Dinner": nothing new' }],
      }),
    );
    renderAt("/buddy?peek=1");
    expect(await screen.findByText("Keeping an eye on 1 thing")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Watching" })).toHaveTextContent('Gmail "Dinner"');
    expect(screen.getByRole("region", { name: "Watching" })).toHaveTextContent("every 5 min");
    expect(screen.getByRole("region", { name: "Recent" })).toHaveTextContent(
      'Checked your email for "Dinner": nothing new',
    );
  });

  it("says it watches nothing and offers Watch my email", async () => {
    vi.mocked(getActivityNow).mockResolvedValue(
      now("idle", "Not watching anything", {
        action: { label: "Watch my email", href: "/connectors?watch=email" },
      }),
    );
    const { unmount } = renderAt("/buddy");
    expect(await screen.findByText("Not watching anything")).toBeInTheDocument();
    unmount();

    renderAt("/buddy?peek=1");
    expect(await screen.findByRole("link", { name: "Watch my email" })).toHaveAttribute(
      "href",
      "/connectors?watch=email",
    );
  });

  it("shows when each watch was checked and checks one now", async () => {
    vi.mocked(checkTriggerNow).mockResolvedValue(undefined);
    vi.mocked(getActivityNow).mockResolvedValue(
      now("watching", 'Watching: Gmail "Do what my emails ask" · checked 40 s ago', {
        watching: [
          {
            text: 'Gmail "Do what my emails ask"',
            every: "every minute",
            next_at: null,
            trigger_id: "t1",
            checked: "checked 40 s ago",
            last_fired: "last fired 3 min ago",
          },
        ],
      }),
    );
    renderAt("/buddy?peek=1");
    const watching = await screen.findByRole("region", { name: "Watching" });
    expect(watching).toHaveTextContent("checked 40 s ago · last fired 3 min ago");
    fireEvent.click(screen.getByRole("button", { name: 'Check Gmail "Do what my emails ask" now' }));
    expect(checkTriggerNow).toHaveBeenCalledWith("t1");
    expect(await screen.findByText("Checking now")).toBeInTheDocument();
  });

  it("says why Check now did not run", async () => {
    vi.mocked(checkTriggerNow).mockRejectedValue(new Error("I just checked. Try again in a few seconds."));
    vi.mocked(getActivityNow).mockResolvedValue(
      now("watching", "Watching", {
        watching: [{ text: 'Gmail "Mail"', every: "every minute", next_at: null, trigger_id: "t1", checked: "checked 2 s ago" }],
      }),
    );
    renderAt("/buddy?peek=1");
    fireEvent.click(await screen.findByRole("button", { name: /Check .* now/ }));
    expect(await screen.findByText("I just checked. Try again in a few seconds.")).toBeInTheDocument();
  });

  it("asks to sign in when signed out", async () => {
    vi.mocked(getActivityNow).mockImplementation(async () => {
      throw Object.assign(new Error("Not signed in"), { status: 401 });
    });
    const { container, unmount } = renderAt("/buddy");
    expect(await screen.findByText("Sign in to Crawler")).toBeInTheDocument();
    expect(container.querySelector("svg.worm")).toHaveClass("worm--idle");
    unmount();
    renderAt("/buddy?peek=1");
    expect((await screen.findAllByRole("link"))[0]).toHaveAttribute("href", "/login");
  });

  it("says Crawler is starting when the server does not answer", async () => {
    vi.mocked(getActivityNow).mockImplementation(async () => {
      throw new TypeError("Failed to fetch");
    });
    const { container } = renderAt("/buddy");
    expect(await screen.findByText("Crawler is starting…")).toBeInTheDocument();
    expect(container.querySelector("svg.worm")).toHaveClass("worm--off");
  });
});
