/**
 * The Crawler buddy: the desktop app's small always-on-top pill (/buddy) with the worm and one
 * line on what Crawler is doing, and its hover card (/buddy?peek=1) with what it is watching (when
 * each was last checked, "Check now") and its last few steps. Watching nothing, the pill says so
 * and a click opens "Watch my email" in the main window.
 *
 * Why it exists: an owner who texts or emails Crawler a task needs to see, without opening
 * anything, that Crawler is alive and what it is doing. The desktop app (windows.rs) shows this
 * page in a transparent, click-through-free little window and its card beside it while the
 * pointer is over the pill. Both windows reach no app command; a link here is a real navigation,
 * which the app opens in the main window instead (to the waiting cards when there are any).
 * Dragging the worm moves the window (data-tauri-drag-region; the only thing the window may ask
 * the app for). Outside the app it is an ordinary page.
 */

import { useSearchParams } from "react-router-dom";
import { ActivityDetails, Worm } from "@/components/CrawlerStatus";
import { statusOf, useActivity } from "@/hooks/useActivity";

export default function Buddy() {
  const peek = useSearchParams()[0].get("peek") === "1";
  const view = useActivity(2000);
  const status = statusOf(view);

  if (peek) {
    // A div, not one big link: the card holds its own links and "Check now" buttons.
    return (
      <div className="buddy-peek" data-state={status.state}>
        <a className="buddy-peek__top" href={status.href}>
          <span className="buddy__label">{status.label}</span>
          <span className="buddy-peek__headline">
            {/* The list below says what is watched; the line need not. */}
            {view.kind === "ok" && status.state === "watching"
              ? `Keeping an eye on ${view.data.watching.length === 1 ? "1 thing" : `${view.data.watching.length} things`}`
              : status.headline}
          </span>
        </a>
        {view.kind === "ok" ? (
          <ActivityDetails data={view.data} recent={3} />
        ) : (
          <span className="activity-details__empty">
            {view.kind === "signed_out" ? "Open Crawler to sign in." : "I'll show what I'm doing once I'm up."}
          </span>
        )}
      </div>
    );
  }

  return (
    <div className="buddy" data-state={status.state}>
      <div className="buddy__pill">
        <div className="buddy__handle" data-tauri-drag-region="deep" title="Drag to move">
          <Worm state={status.state} size={48} />
          {status.pending > 0 && (
            <span className="buddy-badge" aria-label={`${status.pending} waiting for your OK`}>
              {status.pending}
            </span>
          )}
        </div>
        <a className="buddy__text" href={status.href} title={status.headline}>
          <span className="buddy__label">{status.label}</span>
          <span className="buddy__headline" aria-live="polite">
            {status.headline}
          </span>
        </a>
      </div>
    </div>
  );
}
