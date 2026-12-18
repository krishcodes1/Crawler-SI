/**
 * Tests for the Settings search: it finds permission switches by their words and every other
 * section by its name or a related word, toggles a switch in place, leads a pick to its tab, hides
 * owner-only sections from everyone else, and says so when nothing matches.
 */

import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import SettingsSearchResults, { SettingsSearchBox } from "@/components/SettingsSearch";
import { CAPS } from "@/test/capabilities";

function results(query: string, overrides: Partial<Parameters<typeof SettingsSearchResults>[0]> = {}) {
  const props = {
    query,
    capabilities: CAPS,
    editable: true,
    isOwner: true,
    busyKey: null,
    onToggle: vi.fn(),
    onOpen: vi.fn(),
    ...overrides,
  };
  render(<SettingsSearchResults {...props} />);
  return props;
}

describe("Settings search", () => {
  it("finds a section by a related word and opens its tab", () => {
    const { onOpen } = results("phone");
    fireEvent.click(screen.getByRole("button", { name: /Telegram/ }));
    expect(onOpen).toHaveBeenCalledWith({ tab: "approvals", anchor: "settings-telegram" });
  });

  it("finds a switch by its words, toggles it in place and opens it in its category", () => {
    const { onToggle, onOpen } = results("reminders");
    const toggle = screen.getByRole("switch", { name: /Set reminders/ });
    fireEvent.click(toggle);
    expect(onToggle).toHaveBeenCalledWith("reminders", !CAPS.find((c) => c.key === "reminders")!.enabled);
    fireEvent.click(screen.getByRole("button", { name: /Set reminders/ }));
    expect(onOpen).toHaveBeenCalledWith({ tab: "permissions", category: "background", capability: "reminders" });
  });

  it("matches every word, in any order", () => {
    results("password change");
    expect(screen.getByRole("button", { name: /Change password/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Telegram/ })).not.toBeInTheDocument();
  });

  it("keeps owner-only sections from everyone else, and their switches read-only", () => {
    results("card", { isOwner: false, editable: false });
    expect(screen.queryByRole("button", { name: /Payment card/ })).not.toBeInTheDocument();
    cleanupAndCheckReadOnly();
  });

  it("says when nothing matches", () => {
    results("zzzz");
    expect(screen.getByRole("status")).toHaveTextContent('No settings match "zzzz"');
  });

  it("clears with Escape and the clear button", () => {
    const onQueryChange = vi.fn();
    render(<SettingsSearchBox query="tele" onQueryChange={onQueryChange} />);
    fireEvent.keyDown(screen.getByRole("searchbox", { name: "Search settings" }), { key: "Escape" });
    fireEvent.click(screen.getByRole("button", { name: "Clear search" }));
    expect(onQueryChange).toHaveBeenCalledTimes(2);
    expect(onQueryChange).toHaveBeenLastCalledWith("");
  });
});

function cleanupAndCheckReadOnly() {
  for (const toggle of screen.queryAllByRole("switch")) expect(toggle).toBeDisabled();
}
