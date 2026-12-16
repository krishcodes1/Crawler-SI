/**
 * Tests for the Automations page: it lists the user's scheduled tasks, reminders and triggers,
 * pauses a task, shows the server's own sentence when an action is refused, and creates a task
 * with only the tools that were ticked and the browser's time zone. A heartbeat is sent as a quiet
 * hourly interval task with its hooks, and its runs a day are shown against the daily run limit
 * (with a warning past it, overnight windows counted across midnight); a webhook-only task is sent
 * without a time; a webhook token is shown once, on its row.
 *
 * Why it exists: a task created here runs unattended with exactly the tools it lists, so the form
 * must send what the person chose, and a refusal (the switch is off) must reach them as written. A
 * heartbeat sent without `quiet` would message the owner every run, and one over the run limit
 * would have its later runs skipped without the owner knowing why.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/services/api", () => ({
  browserTimeZone: () => "America/New_York",
  listSchedules: vi.fn(),
  listReminders: vi.fn(),
  listTriggers: vi.fn(),
  listScheduleTools: vi.fn(),
  createSchedule: vi.fn(),
  createReminder: vi.fn(),
  cancelReminder: vi.fn(),
  deleteSchedule: vi.fn(),
  deleteTrigger: vi.fn(),
  runScheduleNow: vi.fn(),
  setSchedulePaused: vi.fn(),
  setTriggerPaused: vi.fn(),
  getCapabilities: vi.fn(),
  enableWebhook: vi.fn(),
  disableWebhook: vi.fn(),
  createIMessageTrigger: vi.fn(),
  setTriggerAutopilot: vi.fn(),
  listTriggerRuns: vi.fn(),
}));

import Automations from "@/pages/Automations";
import * as api from "@/services/api";

const mocked = vi.mocked(api);

beforeEach(() => {
  vi.clearAllMocks();
  mocked.listSchedules.mockResolvedValue({
    timezone: "America/New_York",
    count: 1,
    tasks: [
      {
        id: "t1",
        kind: "prompt",
        label: "Canvas summary",
        schedule: "every weekday at 08:00",
        timezone: "America/New_York",
        status: "active",
        next_run_local: "Mon 2026-11-23 08:00",
        last_run_local: null,
        last_status: null,
        prompt: "Summarise Canvas",
      },
    ],
  });
  mocked.listReminders.mockResolvedValue([
    { id: "r1", title: "Submit lab", note: null, due_at: "2026-11-21T14:00:00Z", status: "scheduled" },
  ]);
  mocked.listTriggers.mockResolvedValue([
    {
      id: "g1",
      label: "Grades",
      source: "canvas.grade",
      when: "a new grade is posted on Canvas",
      account: null,
      mode: "notify",
      status: "active",
      last_fired_at: null,
    },
    {
      id: "m1",
      label: "Dinner bookings",
      source: "imessage.received",
      when: "someone you listed texts you",
      account: null,
      mode: "run_task",
      status: "active",
      last_fired_at: null,
      filters: { senders: ["+15551234567"] },
      prompt: "Book the table they ask for.",
      autopilot: false,
    },
  ]);
  mocked.listScheduleTools.mockResolvedValue([
    { name: "canvas.get_upcoming", description: "What's due" },
    { name: "web.search", description: "Search the web" },
  ]);
  mocked.getCapabilities.mockResolvedValue([
    { key: "scheduled_tasks", settings: { run_cap_cents: 5, day_cap_cents: 25, runs_per_day: 24 } },
  ] as never);
});

async function openForm(freq: string) {
  render(<Automations />);
  fireEvent.click(await screen.findByRole("button", { name: /New task/ }));
  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Inbox check-in" } });
  fireEvent.change(screen.getByLabelText("What should Crawler do?"), { target: { value: "Anything urgent?" } });
  fireEvent.change(screen.getByLabelText("Repeat"), { target: { value: freq } });
}

describe("Automations page", () => {
  it("lists everything and pauses a task", async () => {
    render(<Automations />);
    expect(await screen.findByText("Canvas summary")).toBeTruthy();
    expect(screen.getByText("Submit lab")).toBeTruthy();
    expect(screen.getByText("When a new grade is posted on Canvas: messages you")).toBeTruthy();

    mocked.setSchedulePaused.mockResolvedValue();
    fireEvent.click(screen.getByRole("button", { name: "Pause Canvas summary" }));
    await waitFor(() => expect(mocked.setSchedulePaused).toHaveBeenCalledWith("t1", true));
  });

  it("says the task started after Run now", async () => {
    mocked.runScheduleNow.mockResolvedValue();
    render(<Automations />);
    fireEvent.click(await screen.findByRole("button", { name: "Run Canvas summary now" }));
    expect(await screen.findByText(/Started "Canvas summary"/)).toBeTruthy();
  });

  it("shows the server's sentence when an action is refused", async () => {
    mocked.runScheduleNow.mockRejectedValue(new Error("Scheduled tasks are turned off."));
    render(<Automations />);
    fireEvent.click(await screen.findByRole("button", { name: "Run Canvas summary now" }));
    expect(await screen.findByText("Scheduled tasks are turned off.")).toBeTruthy();
  });

  it("creates a task with the ticked tools and the browser's zone", async () => {
    mocked.createSchedule.mockResolvedValue();
    render(<Automations />);
    fireEvent.click(await screen.findByRole("button", { name: /New task/ }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Due soon" } });
    fireEvent.change(screen.getByLabelText("What should Crawler do?"), { target: { value: "List what's due" } });
    fireEvent.click(await screen.findByRole("checkbox", { name: /get upcoming/ }));
    fireEvent.click(screen.getByRole("button", { name: /Save task/ }));

    await waitFor(() =>
      expect(mocked.createSchedule).toHaveBeenCalledWith({
        label: "Due soon",
        prompt: "List what's due",
        freq: "weekdays",
        time: "08:00",
        tools: ["canvas.get_upcoming"],
        timezone: "America/New_York",
      }),
    );
  });

  it("sends a heartbeat as a quiet hourly task with its hooks and shows its runs against the limit", async () => {
    mocked.createSchedule.mockResolvedValue();
    await openForm("interval");
    expect(await screen.findByText(/About 14 runs a day/)).toHaveTextContent("Your limit is 24 runs a day");
    expect(screen.getByText(/About 14 runs a day/)).toHaveTextContent("Quiet runs still count");
    fireEvent.click(screen.getByLabelText("When Crawler starts"));
    fireEvent.change(screen.getByLabelText("Run after this task"), { target: { value: "t1" } });
    fireEvent.click(screen.getByRole("button", { name: /Save task/ }));

    await waitFor(() =>
      expect(mocked.createSchedule).toHaveBeenCalledWith({
        label: "Inbox check-in",
        prompt: "Anything urgent?",
        freq: "interval",
        time: "08:00",
        every_minutes: 60,
        until: "22:00",
        quiet: true,
        tools: [],
        hooks: ["crawler.started", "task.finished:t1"],
        timezone: "America/New_York",
      }),
    );
  });

  it("warns when a heartbeat would go over the daily run limit", async () => {
    await openForm("interval");
    fireEvent.change(screen.getByLabelText("Every"), { target: { value: "30" } });
    expect(await screen.findByText(/About 28 runs a day/)).toHaveTextContent("would go over it");
    // Overnight, 22:00 to 06:00 hourly: 8 runs, inside the limit.
    fireEvent.change(screen.getByLabelText("Every"), { target: { value: "60" } });
    fireEvent.change(screen.getByLabelText(/^From/), { target: { value: "22:00" } });
    fireEvent.change(screen.getByLabelText("Until"), { target: { value: "06:00" } });
    expect(await screen.findByText(/About 8 runs a day \(overnight/)).not.toHaveTextContent("would go over");
  });

  it("counts a heartbeat's runs as the server does", async () => {
    await openForm("interval");
    // 08:00 to 22:00, end exclusive: every 15 minutes is 56 runs; every 4 hours 8, 12, 16, 20.
    fireEvent.change(screen.getByLabelText("Every"), { target: { value: "15" } });
    expect(await screen.findByText(/About 56 runs a day/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Every"), { target: { value: "240" } });
    expect(await screen.findByText(/About 4 runs a day/)).toBeTruthy();
  });

  it("sends a webhook-only task without a time", async () => {
    mocked.createSchedule.mockResolvedValue();
    await openForm("event");
    expect(screen.queryByLabelText(/^Time/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Save task/ }));
    await waitFor(() => expect(mocked.createSchedule).toHaveBeenCalledTimes(1));
    const body = mocked.createSchedule.mock.calls[0][0];
    expect(body.freq).toBe("event");
    expect("time" in body).toBe(false);
  });

  it("shows a new webhook token once, on its row", async () => {
    mocked.enableWebhook.mockResolvedValue({ task_id: "t1", url: "/api/webhooks/t1", token: "SECRET-TOKEN" });
    mocked.disableWebhook.mockResolvedValue();
    render(<Automations />);
    fireEvent.click(await screen.findByRole("button", { name: "Turn on webhook for Canvas summary" }));
    expect(await screen.findByText(/Bearer SECRET-TOKEN/)).toBeTruthy();
    expect(screen.getByText(/not shown again/)).toBeTruthy();
    expect(screen.getByText(/Tailscale or an SSH tunnel/)).toBeTruthy();
    expect(mocked.enableWebhook).toHaveBeenCalledWith("t1");
  });

  it("lists a heartbeat's hooks and webhook, and turns the webhook off", async () => {
    mocked.listSchedules.mockResolvedValue({
      timezone: "America/New_York",
      count: 1,
      tasks: [
        {
          id: "t2",
          kind: "prompt",
          label: "Inbox check-in",
          schedule: "Every hour from 8:00 AM to 10:00 PM",
          timezone: "America/New_York",
          status: "active",
          next_run_local: null,
          last_run_local: null,
          last_status: null,
          quiet: true,
          hooks: ["crawler.started"],
          webhook: true,
        },
      ],
    });
    mocked.disableWebhook.mockResolvedValue();
    render(<Automations />);
    expect(await screen.findByText("Heartbeat: only messages you when something needs you")).toBeTruthy();
    expect(screen.getByText("Also runs when Crawler starts")).toBeTruthy();
    expect(screen.getByText("Webhook on")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Turn off webhook for Inbox check-in" }));
    await waitFor(() => expect(mocked.disableWebhook).toHaveBeenCalledWith("t2"));
  });

  it("turns Book without asking on for an iMessage trigger and shows its runs", async () => {
    mocked.setTriggerAutopilot.mockResolvedValue();
    mocked.listTriggerRuns.mockResolvedValue([
      { id: "run1", status: "ok", started_at: "2026-12-16T18:00:00Z", finished_at: null, cost_usd: 0.42 },
    ]);
    render(<Automations />);
    expect(await screen.findByText("When +15551234567 texts you: Book the table they ask for.")).toBeTruthy();
    fireEvent.click(screen.getByRole("checkbox", { name: /Book without asking/ }));
    await waitFor(() => expect(mocked.setTriggerAutopilot).toHaveBeenCalledWith("m1", true));
    fireEvent.click(screen.getByRole("button", { name: "Recent runs of Dinner bookings" }));
    expect(await screen.findByText(/ok \(\$0\.42\)/)).toBeTruthy();
  });

  it("creates an iMessage trigger with the people listed", async () => {
    mocked.createIMessageTrigger.mockResolvedValue();
    render(<Automations />);
    fireEvent.click(await screen.findByRole("button", { name: /New iMessage trigger/ }));
    fireEvent.change(screen.getByLabelText(/Who to listen to/), { target: { value: "+1 555 123 4567, pal@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: /Save trigger/ }));
    await waitFor(() =>
      expect(mocked.createIMessageTrigger).toHaveBeenCalledWith(
        expect.objectContaining({ label: "Dinner bookings", senders: ["+1 555 123 4567", "pal@example.com"] }),
      ),
    );
  });
});
