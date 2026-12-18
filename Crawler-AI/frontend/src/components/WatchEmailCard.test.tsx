/**
 * Tests for the "Watch my email" card: it shows once Google is connected, Turn on sends the
 * addresses and "Book without asking" to POST /triggers/email, Not now hides it (unless the buddy
 * asked for it), and with no Google it says to connect first.
 *
 * Why it exists: this card is the one click between "Google connected" and "email Crawler and it
 * books the table"; it must send exactly the contract the setup chat also uses.
 */

import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Connector } from "@/types";

vi.mock("@/services/api", () => ({ listTriggers: vi.fn(), watchMyEmail: vi.fn() }));

import WatchEmailCard from "@/components/WatchEmailCard";
import { listTriggers, watchMyEmail } from "@/services/api";

const google = { id: "c1", connector_type: "google_workspace", display_name: "me@gmail.com", is_active: true } as Connector;

describe("WatchEmailCard", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.mocked(listTriggers).mockResolvedValue([]);
    vi.mocked(watchMyEmail).mockReset();
  });

  it("turns on with the added address and Book without asking", async () => {
    vi.mocked(watchMyEmail).mockResolvedValue({
      id: "t1",
      label: "Do what my emails ask",
      source: "email.new",
      when: "",
      account: "me@gmail.com",
      mode: "run_task",
      status: "active",
      last_fired_at: null,
      filters: { senders: ["pal@example.com"], autopilot: true },
      autopilot: true,
    });
    render(<WatchEmailCard google={google} asked={false} />);
    expect(screen.getByRole("heading", { name: "Watch my email" })).toBeInTheDocument();
    expect(screen.getByText("me@gmail.com")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Add another address"), { target: { value: "Pal@Example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    fireEvent.click(screen.getByLabelText(/Book without asking/));
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
    expect(await screen.findByText(/On\. Email me and I'll do it and reply/)).toBeInTheDocument();
    expect(watchMyEmail).toHaveBeenCalledWith({ senders: ["pal@example.com"], book_without_asking: true });
    expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
  });

  it("hides on Not now, but shows again when the buddy asks for it", () => {
    const { rerender } = render(<WatchEmailCard google={google} asked={false} />);
    fireEvent.click(screen.getByRole("button", { name: "Not now" }));
    expect(screen.queryByRole("heading", { name: "Watch my email" })).not.toBeInTheDocument();
    rerender(<WatchEmailCard google={google} asked />);
    expect(screen.getByRole("heading", { name: "Watch my email" })).toBeInTheDocument();
  });

  it("says to connect Google first when asked without it", () => {
    const { rerender } = render(<WatchEmailCard google={null} asked={false} />);
    expect(screen.queryByRole("heading", { name: "Watch my email" })).not.toBeInTheDocument();
    rerender(<WatchEmailCard google={null} asked />);
    expect(screen.getByText(/Connect Google below first/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Turn on" })).not.toBeInTheDocument();
  });
});
