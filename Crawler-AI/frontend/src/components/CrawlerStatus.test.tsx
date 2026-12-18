/**
 * Tests for the sidebar's status chip: it shows the state and headline, opens "What Crawler is
 * doing" with the Watching and Recent lists, and links to the waiting requests.
 *
 * Why it exists: the main window must say what Crawler is doing as plainly as the buddy does.
 */

import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

vi.mock("@/services/api", () => ({ getActivityNow: vi.fn() }));

import { StatusChip } from "@/components/CrawlerStatus";
import { getActivityNow } from "@/services/api";

describe("StatusChip", () => {
  it("opens what Crawler is doing", async () => {
    vi.mocked(getActivityNow).mockResolvedValue({
      state: "waiting_for_you",
      headline: "Waiting for your OK to send an email",
      pending_approvals: 1,
      watching: [{ text: 'Gmail "Dinner"', every: "every 5 min", next_at: null }],
      recent: [{ at: "2026-12-16T10:00:00Z", text: 'Trigger "Dinner" fired' }],
    });
    render(
      <MemoryRouter>
        <StatusChip />
      </MemoryRouter>,
    );
    const chip = await screen.findByRole("button", { name: /Needs your OK/ });
    expect(chip).toHaveTextContent("Send an email");
    expect(chip).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByLabelText("1 waiting for your OK")).toBeInTheDocument();

    fireEvent.click(chip);
    const panel = screen.getByRole("region", { name: "What Crawler is doing" });
    expect(chip).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("region", { name: "Watching" })).toHaveTextContent('Gmail "Dinner"');
    expect(screen.getByRole("region", { name: "Recent" })).toHaveTextContent('Trigger "Dinner" fired');
    expect(screen.getByRole("link", { name: /waiting for your OK/ })).toHaveAttribute("href", "/activity");

    fireEvent.keyDown(document, { key: "Escape" });
    expect(panel).not.toBeInTheDocument();
  });

  it("says when there is nothing to watch yet", async () => {
    vi.mocked(getActivityNow).mockResolvedValue({
      state: "idle",
      headline: "Nothing to do. Ask me anything.",
      pending_approvals: 0,
      watching: [],
      recent: [],
    });
    render(
      <MemoryRouter>
        <StatusChip />
      </MemoryRouter>,
    );
    fireEvent.click(await screen.findByRole("button", { name: /Ready/ }));
    expect(screen.getByText(/Ask me to tell you when an email arrives/)).toBeInTheDocument();
    expect(screen.getByText("Nothing since Crawler started.")).toBeInTheDocument();
  });
});
