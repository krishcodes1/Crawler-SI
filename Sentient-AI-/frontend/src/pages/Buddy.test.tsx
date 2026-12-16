/**
 * Tests for the Crawler buddy page (/buddy and its hover card /buddy?peek=1): each state shows its
 * worm animation and one-line headline, the card lists Watching and Recent, and a signed-out or
 * unreachable Crawler says so instead of going blank.
 *
 * Why it exists: the buddy is how the owner tells Crawler is alive; a wrong or empty line is the
 * exact "left in the dark" it is there to end.
 */

import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import type { ActivityNow, ActivityState } from "@/types";

vi.mock("@/services/api", () => ({ getActivityNow: vi.fn() }));

import Buddy from "@/pages/Buddy";
import { getActivityNow } from "@/services/api";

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
    renderAt("/buddy");
    expect(await screen.findByLabelText("2 waiting for your OK")).toHaveTextContent("2");
    expect(screen.getByRole("link")).toHaveAttribute("href", "/activity");
    expect(screen.getByText("2 requests are waiting")).toBeInTheDocument();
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

  it("asks to sign in when signed out", async () => {
    vi.mocked(getActivityNow).mockImplementation(async () => {
      throw Object.assign(new Error("Not signed in"), { status: 401 });
    });
    const { container } = renderAt("/buddy");
    expect(await screen.findByText("Sign in to Crawler")).toBeInTheDocument();
    expect(screen.getByRole("link")).toHaveAttribute("href", "/login");
    expect(container.querySelector("svg.worm")).toHaveClass("worm--idle");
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
