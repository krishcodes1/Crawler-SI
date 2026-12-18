/**
 * useActivity polls GET /activity/now while the page is visible; statusOf turns what it got
 * (or why it got nothing) into the state, words and link the buddy and the status chip show.
 *
 * Why it exists: the desktop buddy window and the sidebar chip show the same thing and must agree
 * on it, including the two cases the server cannot answer: nobody signed in, and Crawler not
 * answering at all.
 */

import { useEffect, useState } from "react";
import { getActivityNow } from "@/services/api";
import type { ActivityNow, ActivityState } from "@/types";

export type ActivityView =
  | { kind: "loading" }
  | { kind: "ok"; data: ActivityNow }
  | { kind: "signed_out" }
  | { kind: "down" };

/** Polls every `intervalMs`, skipping while the page is hidden and asking again as it shows. */
export function useActivity(intervalMs: number): ActivityView {
  const [view, setView] = useState<ActivityView>({ kind: "loading" });
  useEffect(() => {
    let alive = true;
    let inFlight = false;
    const tick = () => {
      if (inFlight || document.visibilityState === "hidden") return;
      inFlight = true;
      // Inside a promise, so even a throw on the way (a test's partial mock
      // of the api module) reads as "not answering" instead of crashing.
      Promise.resolve()
        .then(() => getActivityNow())
        .then((data) => {
          if (alive) setView({ kind: "ok", data });
        })
        .catch((err: { status?: number }) => {
          if (!alive) return;
          const signedOut = err?.status === 401 || err?.status === 403;
          setView({ kind: signedOut ? "signed_out" : "down" });
        })
        .finally(() => {
          inFlight = false;
        });
    };
    tick();
    const timer = window.setInterval(tick, intervalMs);
    document.addEventListener("visibilitychange", tick);
    return () => {
      alive = false;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [intervalMs]);
  return view;
}

export interface Status {
  state: ActivityState;
  /** A word or two for the state ("Watching"). */
  label: string;
  headline: string;
  pending: number;
  /** Where a click goes: the waiting cards, sign-in, "Watch my email" when nothing is watched, or the chat. */
  href: string;
}

const LABELS: Record<ActivityState, string> = {
  working: "Working",
  waiting_for_you: "Needs your OK",
  watching: "Watching",
  idle: "Ready",
  paused: "Paused",
  off: "Offline",
};

/** The headline without what the label already says ("Watching", "Needs your OK"). */
function short(state: ActivityState, headline: string, pending: number): string {
  if (state === "watching") return headline.replace(/^Watching: /, "");
  if (state === "waiting_for_you") {
    if (pending > 1) return `${pending} requests are waiting`;
    const rest = headline.replace(/^Waiting for your OK to /, "");
    return rest.charAt(0).toUpperCase() + rest.slice(1);
  }
  return headline;
}

export function statusOf(view: ActivityView): Status {
  switch (view.kind) {
    case "loading":
      return { state: "off", label: "Crawler", headline: "Waking up…", pending: 0, href: "/" };
    case "signed_out":
      return { state: "idle", label: "Signed out", headline: "Sign in to Crawler", pending: 0, href: "/login" };
    case "down":
      return { state: "off", label: LABELS.off, headline: "Crawler is starting…", pending: 0, href: "/" };
    case "ok": {
      const { state, headline, pending_approvals: pending } = view.data;
      return {
        state,
        label: LABELS[state] ?? "Crawler",
        headline: short(state, headline, pending),
        pending,
        href: pending > 0 ? "/activity" : (view.data.action?.href ?? "/"),
      };
    }
  }
}
