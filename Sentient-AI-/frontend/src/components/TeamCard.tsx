/**
 * TeamCard: the compact panel under a reply the agent team produced — how it was checked, what
 * it cost, and one row per sub-task with its model, status and retries.
 *
 * Why it exists: A team reply is only as trustworthy as its checks, so the reader sees whether
 * they passed. Goals are written by a model, so they render as plain text only.
 */

import { useState } from "react";
import type { TeamSummary } from "@/types";

const TITLES: Record<TeamSummary["status"], string> = {
  running: "Team working",
  verified: "Checked by the team",
  partial: "Partly done",
  unverified: "Not fully verified",
  budget: "Not fully verified",
  stopped: "Stopped",
};

export default function TeamCard({ team }: { team: TeamSummary }) {
  // null until the reader toggles: open while the turn runs, the header alone once done.
  const [open, setOpen] = useState<boolean | null>(null);
  const expanded = open ?? team.status === "running";
  const cost = typeof team.cost_usd === "number" ? ` · $${team.cost_usd.toFixed(3)}` : "";
  return (
    <div
      className="mb-2 rounded-[10px] text-xs"
      style={{ background: "var(--bg-input)", border: "1px solid var(--claw-border)" }}
    >
      <button
        type="button"
        aria-expanded={expanded}
        onClick={() => setOpen(!expanded)}
        className="w-full flex items-center justify-between gap-2 px-3 py-2 text-left"
      >
        <span className="eyebrow" style={{ color: "var(--text-secondary)" }}>
          {TITLES[team.status]}
        </span>
        <span className="mono-tag" style={{ color: "var(--text-muted)" }}>
          {team.subtasks.length} {team.subtasks.length === 1 ? "step" : "steps"}
          {cost}
        </span>
      </button>
      {expanded && (
        <ul className="px-3 pb-2 space-y-1.5">
          {team.subtasks.map((t) => (
            <li key={t.id} className="flex items-start gap-2">
              <span className="mono-tag shrink-0" style={{ color: "var(--text-muted)" }}>
                {t.id}
              </span>
              <span
                className="flex-1 min-w-0 line-clamp-2"
                style={{ color: "var(--text-secondary)" }}
              >
                {t.goal}
              </span>
              {t.model && (
                <span className="mono-tag shrink-0" style={{ color: "var(--text-muted)" }}>
                  {t.model}
                </span>
              )}
              {t.attempts && t.attempts > 1 ? (
                <span className="mono-tag shrink-0" style={{ color: "var(--text-muted)" }}>
                  attempt {t.attempts}
                </span>
              ) : null}
              <span
                className="mono-tag shrink-0"
                style={{ color: t.status === "failed" ? "var(--accent-danger)" : "var(--text-secondary)" }}
              >
                {t.status}
              </span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
