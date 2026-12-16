/**
 * Crawler's status in pictures and words: the worm mascot (one animation per state), the
 * "Watching" (when each watch was last checked and fired, and "Check now") and "Recent" lists,
 * and the sidebar's status chip with its "What Crawler is doing" panel. Watching nothing, it says
 * so and offers "Watch my email".
 *
 * Why it exists: the owner must always be able to tell that Crawler is alive and what it is up
 * to. The desktop buddy window (pages/Buddy.tsx) and the main window's sidebar show the same
 * worm and lists, so they live here once. Animations are CSS (globals.css, "Crawler buddy") and
 * stop under prefers-reduced-motion.
 */

import { useEffect, useId, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { ChevronDown } from "lucide-react";
import { statusOf, useActivity } from "@/hooks/useActivity";
import { checkTriggerNow } from "@/services/api";
import { errorText } from "@/components/formStyles";
import type { ActivityNow, ActivityState } from "@/types";

function clock(iso: string): string {
  const at = new Date(iso);
  return Number.isNaN(at.getTime())
    ? ""
    : at.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

/** Crawler's own little worm: four rounded segments, two dot eyes, the brand orange. */
export function Worm({ state, size = 44 }: { state: ActivityState; size?: number }) {
  const gradient = `worm-${useId().replace(/[^a-zA-Z0-9-]/g, "")}`;
  const asleep = state === "paused" || state === "off";
  return (
    <svg
      className={`worm worm--${state}`}
      data-state={state}
      viewBox="0 0 64 40"
      width={size}
      height={(size * 40) / 64}
      aria-hidden
      focusable="false"
    >
      <defs>
        <linearGradient id={gradient} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0" stopColor="#ff9466" />
          <stop offset="1" stopColor="#e8571f" />
        </linearGradient>
      </defs>
      {/* worm__walk paces the buddy window's worm back and forth while it works. */}
      <g className="worm__walk">
        <g className="worm__body">
          <ellipse className="worm__shadow" cx="31" cy="35.5" rx="22" ry="2" />
          {[
            [11, 28, 6.5],
            [20, 27, 7.8],
            [30, 25.5, 9],
          ].map(([cx, cy, r], i) => (
            <circle
              key={cx}
              className={`worm__skin worm__seg worm__seg--${3 - i}`}
              cx={cx}
              cy={cy}
              r={r}
              fill={`url(#${gradient})`}
            />
          ))}
          <g className="worm__head">
            <circle cx="44" cy="21" r="11.5" fill={`url(#${gradient})`} className="worm__skin" />
            <ellipse cx="40" cy="14.5" rx="4.2" ry="2.4" fill="#fff" opacity="0.38" />
            <circle cx="38.6" cy="25.4" r="1.9" fill="#ff4f6d" opacity="0.32" />
            <circle cx="50.4" cy="25.4" r="1.9" fill="#ff4f6d" opacity="0.32" />
            {asleep ? (
              <path
                className="worm__lids"
                d="M39.2 21.2q2 1.8 4 0M45.6 21.2q2 1.8 4 0"
                fill="none"
                stroke="#2a1a12"
                strokeWidth="1.4"
                strokeLinecap="round"
              />
            ) : (
              <g className="worm__eyes" fill="#2a1a12">
                <circle cx="41.2" cy="20.4" r="1.9" />
                <circle cx="47.6" cy="20.4" r="1.9" />
                <circle cx="41.8" cy="19.7" r="0.55" fill="#fff" />
                <circle cx="48.2" cy="19.7" r="0.55" fill="#fff" />
              </g>
            )}
            <path
              d={state === "waiting_for_you" ? "M42.4 25.6q2 1.4 4 0" : "M42.2 25.2q2.2 2 4.4 0"}
              fill="none"
              stroke="#2a1a12"
              strokeWidth="1.3"
              strokeLinecap="round"
            />
          </g>
        </g>
      </g>
      {asleep && (
        <g className="worm__zzz" fill="currentColor">
          <text x="54" y="12" fontSize="11">z</text>
          <text x="61" y="4" fontSize="8">z</text>
        </g>
      )}
    </svg>
  );
}

/** "Check now" for one trigger; what the check finds shows in "Recent" like any check. */
function CheckNow({ id, label }: { id: string; label: string }) {
  const [said, setSaid] = useState<string | null>(null);
  const check = () => {
    setSaid("Checking…");
    checkTriggerNow(id)
      .then(() => setSaid("Checking now"))
      .catch((err: unknown) => setSaid(errorText(err, "Couldn't check. Try again.")))
      // The server takes one check per 10 s; the button comes back after that.
      .finally(() => window.setTimeout(() => setSaid(null), 10_000));
  };
  return said ? (
    <span className="activity-details__when" role="status">
      {said}
    </span>
  ) : (
    <button type="button" className="activity-details__check" onClick={check} aria-label={`Check ${label} now`}>
      Check now
    </button>
  );
}

/** The "Watching" and "Recent" lists. */
export function ActivityDetails({ data, recent = 5 }: { data: ActivityNow; recent?: number }) {
  return (
    <div className="activity-details">
      <section aria-label="Watching">
        <h3 className="activity-details__title">Watching</h3>
        {data.watching.length ? (
          <ul>
            {data.watching.map((w, i) => (
              <li key={w.trigger_id ?? i} className="activity-details__watch">
                <span className="activity-details__what">{w.text}</span>
                <span className="activity-details__when">
                  {[w.checked ?? w.every, w.last_fired, !w.checked && w.next_at ? `next ${clock(w.next_at)}` : ""]
                    .filter(Boolean)
                    .join(" · ")}
                </span>
                {w.trigger_id && <CheckNow id={w.trigger_id} label={w.text} />}
              </li>
            ))}
          </ul>
        ) : data.action ? (
          <p className="activity-details__empty">
            Not watching anything.{" "}
            <a className="activity-details__action" href={data.action.href}>
              {data.action.label}
            </a>
          </p>
        ) : (
          <p className="activity-details__empty">
            Nothing yet. Ask me to tell you when an email arrives, or to do something on a schedule.
          </p>
        )}
      </section>
      <section aria-label="Recent">
        <h3 className="activity-details__title">Recent</h3>
        {data.recent.length ? (
          <ul>
            {data.recent.slice(0, recent).map((r, i) => (
              <li key={i}>
                <time dateTime={r.at}>{clock(r.at)}</time>
                <span className="activity-details__what">{r.text}</span>
              </li>
            ))}
          </ul>
        ) : (
          <p className="activity-details__empty">Nothing since Crawler started.</p>
        )}
      </section>
    </div>
  );
}

/** The sidebar's status chip: worm, state and headline; it opens "What Crawler is doing". */
export function StatusChip() {
  const view = useActivity(4000);
  const status = statusOf(view);
  const [open, setOpen] = useState(false);
  const panelId = useId();
  const wrapRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    const onClick = (e: MouseEvent) => {
      if (!wrapRef.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("mousedown", onClick);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("mousedown", onClick);
    };
  }, [open]);

  return (
    <div ref={wrapRef} className="status-chip-wrap">
      <button
        type="button"
        className="status-chip"
        data-state={status.state}
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen((o) => !o)}
      >
        <Worm state={status.state} size={34} />
        <span className="status-chip__text">
          <span className="status-chip__label">{status.label}</span>
          <span className="status-chip__headline">{status.headline}</span>
        </span>
        {status.pending > 0 && (
          <span className="buddy-badge" aria-label={`${status.pending} waiting for your OK`}>
            {status.pending}
          </span>
        )}
        <ChevronDown size={14} aria-hidden className="status-chip__chevron" />
      </button>
      {open && (
        <div id={panelId} role="region" aria-label="What Crawler is doing" className="status-panel">
          <h2 className="status-panel__title">What Crawler is doing</h2>
          {/* When watching, the list below already says it. */}
          {status.state !== "watching" && <p className="status-panel__headline">{status.headline}</p>}
          {status.pending > 0 && (
            <Link to="/activity" className="status-panel__link" onClick={() => setOpen(false)}>
              Review {status.pending === 1 ? "the request" : `${status.pending} requests`} waiting for your OK
            </Link>
          )}
          {view.kind === "ok" && <ActivityDetails data={view.data} />}
        </div>
      )}
    </div>
  );
}
