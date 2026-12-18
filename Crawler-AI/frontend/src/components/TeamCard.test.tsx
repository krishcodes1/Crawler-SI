/**
 * Tests for TeamCard: the header by status, one row per sub-task with a text status chip, the
 * toggle, plain-text goals, and expanded-while-running / collapsed-when-done.
 *
 * Why it exists: Guards the card that tells the reader how far to trust a team reply, and that
 * model-written goals are never rendered as markup.
 */

import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import TeamCard from "@/components/TeamCard";
import type { TeamSummary } from "@/types";

const DONE: TeamSummary = {
  task_id: "t1",
  status: "verified",
  cost_usd: 0.0123,
  subtasks: [
    { id: "s1", goal: "Find the file", tier: "cheap", model: "claude-haiku-4-5", status: "passed", attempts: 1 },
    { id: "s2", goal: "<b>Summarise</b> it", tier: "standard", model: "m2", status: "failed", attempts: 3 },
    { id: "s3", goal: "Tidy up", tier: "cheap", status: "skipped" },
  ],
};

describe("TeamCard", () => {
  it("is collapsed to its header once done, and the toggle shows the rows", () => {
    render(<TeamCard team={DONE} />);
    const toggle = screen.getByRole("button", { name: /Checked by the team/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    // No cost or model ids in a chat reply.
    expect(toggle).not.toHaveTextContent("$");
    expect(screen.queryByText("Find the file")).toBeNull();
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("Find the file")).toBeInTheDocument();
    expect(screen.getByText("failed")).toBeInTheDocument();
    expect(screen.getByText("skipped")).toBeInTheDocument();
    expect(screen.getByText("attempt 3")).toBeInTheDocument();
    expect(screen.queryByText("claude-haiku-4-5")).toBeNull();
    expect(screen.queryByText("attempt 1")).toBeNull();
    fireEvent.click(toggle);
    expect(screen.queryByText("Find the file")).toBeNull();
  });

  it("shows goals as plain text, never markup", () => {
    const { container } = render(<TeamCard team={DONE} />);
    fireEvent.click(screen.getByRole("button"));
    expect(container.querySelector("b")).toBeNull();
    expect(screen.getByText("<b>Summarise</b> it")).toBeInTheDocument();
  });

  it("is expanded while running, with waiting rows", () => {
    render(
      <TeamCard
        team={{ task_id: "t", status: "running", subtasks: [{ id: "s1", goal: "Go", tier: "cheap", status: "waiting" }] }}
      />,
    );
    expect(screen.getByRole("button")).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("waiting")).toBeInTheDocument();
  });

  it("titles partial, unverified, stopped and budget runs", () => {
    const { rerender } = render(<TeamCard team={{ ...DONE, status: "partial" }} />);
    expect(screen.getByRole("button")).toHaveTextContent("Partly done");
    rerender(<TeamCard team={{ ...DONE, status: "unverified" }} />);
    expect(screen.getByRole("button")).toHaveTextContent("Not fully verified");
    rerender(<TeamCard team={{ ...DONE, status: "stopped" }} />);
    expect(screen.getByRole("button")).toHaveTextContent("Stopped");
    rerender(<TeamCard team={{ ...DONE, status: "budget" }} />);
    expect(screen.getByRole("button")).toHaveTextContent("Not fully verified");
  });
});
