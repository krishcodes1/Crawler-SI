/**
 * Tests for "Use my browser" in Settings → Permissions: they prove its switch sits under Your
 * computer and calls onToggle, and its one picker offers the Mac's default (named) plus the
 * browsers found on this Mac, shows the stored choice, saves `{ browser: key }` when picked, says
 * macOS asks once for Automation, and is disabled for a reader who cannot edit.
 *
 * Why it exists: The owner sets this up with one switch and one picker and nothing else; this
 * guards against the picker saving a value the server would not know, or vanishing.
 */

import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import CapabilityList from "@/components/CapabilityList";
import CapabilitySettings from "@/components/CapabilitySettings";
import { CAPS } from "@/test/capabilities";
import type { CapabilityStatus } from "@/types";

vi.mock("@/services/api", () => ({
  getMyBrowsers: vi.fn(async () => ({
    browsers: [
      { key: "chrome", label: "Google Chrome" },
      { key: "arc", label: "Arc" },
    ],
    default: "arc",
  })),
}));

function myBrowser(settings?: Record<string, unknown>, enabled = false): CapabilityStatus {
  return {
    ...CAPS[0],
    key: "my_browser",
    label: "Use my browser",
    description: "Crawler does web tasks in your own browser, signed in as you. Move the mouse to stop it.",
    risk: "high",
    enabled,
    default_enabled: false,
    effective: enabled ? "on" : "off",
    tools: [],
    settings,
  };
}

describe("Use my browser", () => {
  it("is one switch under Your computer", async () => {
    const onToggle = vi.fn();
    render(
      <CapabilityList
        items={[CAPS[0], myBrowser()]}
        editable
        onToggle={onToggle}
        onRequestAccess={vi.fn()}
        onInstall={vi.fn()}
      />,
    );
    await userEvent.click(screen.getByRole("switch", { name: /use my browser/i }));
    expect(onToggle).toHaveBeenCalledWith("my_browser", true);
  });

  it("picks the Mac's default or an installed browser and saves the key", async () => {
    const onChange = vi.fn();
    render(<CapabilitySettings item={myBrowser({ browser: "default" })} editable onChange={onChange} />);
    const picker = screen.getByLabelText("Browser");
    expect(picker).toHaveValue("default");
    await waitFor(() => expect(screen.getByRole("option", { name: "Your Mac's default (Arc)" })).toBeInTheDocument());
    expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual([
      "Your Mac's default (Arc)",
      "Google Chrome",
      "Arc",
    ]);
    await userEvent.selectOptions(picker, "chrome");
    expect(onChange).toHaveBeenCalledWith({ browser: "chrome" });
    expect(screen.getByText(/macOS asks once/)).toBeInTheDocument();
  });

  it("shows the stored browser and is disabled for a reader", async () => {
    render(<CapabilitySettings item={myBrowser({ browser: "chrome" })} editable={false} onChange={vi.fn()} />);
    await waitFor(() => expect(screen.getByLabelText("Browser")).toHaveValue("chrome"));
    expect(screen.getByLabelText("Browser")).toBeDisabled();
  });
});
