/**
 * Tests for QuickAskChips: they prove a suggestion chip sends its own text (and only when clicked),
 * a reason replaces the chips with one line, and the panel coming back asks again while an answer
 * from an earlier open is dropped.
 *
 * Why it exists: A chip is sent as the user's own message, so it must send exactly what it shows,
 * and a slow answer about the app the user was in before must never replace the current one.
 */

import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/services/api", () => ({ getSuggestions: vi.fn() }));

import QuickAskChips from "@/components/QuickAskChips";
import { getSuggestions, type QuickAskSuggestions } from "@/services/api";

function answer(suggestions: string[], reason: string | null = null): QuickAskSuggestions {
  return { suggestions, app: "Mail", reason };
}

beforeEach(() => vi.mocked(getSuggestions).mockReset());
afterEach(() => vi.restoreAllMocks());

describe("QuickAskChips", () => {
  it("sends a chip's text when it is clicked, and nothing before", async () => {
    vi.mocked(getSuggestions).mockResolvedValue(answer(["Add this to my calendar", "Draft a reply"]));
    const onPick = vi.fn();
    render(<QuickAskChips disabled={false} sending={false} onPick={onPick} />);

    const chip = await screen.findByRole("button", { name: "Draft a reply" });
    expect(onPick).not.toHaveBeenCalled();
    await userEvent.click(chip);

    expect(onPick).toHaveBeenCalledExactlyOnceWith("Draft a reply");
    expect(screen.queryByRole("button", { name: "Add this to my calendar" })).not.toBeInTheDocument();
  });

  it("shows the reason instead of chips when there are none", async () => {
    vi.mocked(getSuggestions).mockResolvedValue(
      answer([], "Turn on “See my screen” in Settings → Permissions to get suggestions here."),
    );
    render(<QuickAskChips disabled={false} sending={false} onPick={vi.fn()} />);

    expect(await screen.findByText(/Turn on “See my screen”/)).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("asks again when the panel comes back and drops the earlier open's late answer", async () => {
    let finishFirst: (r: QuickAskSuggestions) => void = () => {};
    vi.mocked(getSuggestions)
      .mockReturnValueOnce(new Promise((resolve) => (finishFirst = resolve)))
      .mockResolvedValueOnce(answer(["Summarize this"]));
    vi.spyOn(Date, "now").mockReturnValue(10_000);
    render(<QuickAskChips disabled={false} sending={false} onPick={vi.fn()} />);

    vi.spyOn(Date, "now").mockReturnValue(20_000);
    act(() => {
      window.dispatchEvent(new Event("focus"));
    });
    expect(await screen.findByRole("button", { name: "Summarize this" })).toBeInTheDocument();

    await act(async () => finishFirst(answer(["Compare prices"])));
    expect(screen.queryByRole("button", { name: "Compare prices" })).not.toBeInTheDocument();
    expect(getSuggestions).toHaveBeenCalledTimes(2);
  });
});
