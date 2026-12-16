/**
 * Tests for TouchIdSettings: hidden where Touch ID can't work, sends the password to turn it on,
 * and keeps it off (with the server's reason) when the password is refused.
 *
 * Why it exists: Guards the one place that adds a way into the owner's account.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

vi.mock("@/services/api", () => ({
  getTouchIdStatus: vi.fn(),
  enableTouchId: vi.fn(),
  disableTouchId: vi.fn(),
}));

import TouchIdSettings from "@/components/TouchIdSettings";
import { disableTouchId, enableTouchId, getTouchIdStatus } from "@/services/api";

beforeEach(() => vi.resetAllMocks());

function turnOn(password: string) {
  fireEvent.change(screen.getByLabelText(/your password/i), { target: { value: password } });
  fireEvent.click(screen.getByRole("button", { name: "Turn on Touch ID" }));
}

it("shows nothing where Touch ID is unavailable", async () => {
  vi.mocked(getTouchIdStatus).mockResolvedValue({ available: false, enabled: false });
  const { container } = render(<TouchIdSettings />);
  await waitFor(() => expect(getTouchIdStatus).toHaveBeenCalled());
  expect(container).toBeEmptyDOMElement();
});

it("turns on with the password, then off again", async () => {
  vi.mocked(getTouchIdStatus).mockResolvedValue({ available: true, enabled: false });
  render(<TouchIdSettings />);
  await screen.findByRole("button", { name: "Turn on Touch ID" });
  turnOn("password-123");
  fireEvent.click(await screen.findByRole("button", { name: "Turn off Touch ID" }));
  expect(enableTouchId).toHaveBeenCalledWith("password-123");
  expect(await screen.findByLabelText(/your password/i)).toHaveValue("");
  expect(disableTouchId).toHaveBeenCalled();
});

it("stays off when the password is refused", async () => {
  vi.mocked(getTouchIdStatus).mockResolvedValue({ available: true, enabled: false });
  vi.mocked(enableTouchId).mockRejectedValue(new Error("Current password is incorrect"));
  render(<TouchIdSettings />);
  await screen.findByRole("button", { name: "Turn on Touch ID" });
  turnOn("wrong-password");
  expect(await screen.findByRole("alert")).toHaveTextContent("Current password is incorrect");
  expect(screen.getByRole("button", { name: "Turn on Touch ID" })).toBeInTheDocument();
});
