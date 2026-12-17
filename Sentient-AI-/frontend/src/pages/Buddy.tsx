/**
 * The Crawler buddy: the desktop app's worm in a corner of the screen (/buddy), animated by what
 * Crawler is doing, with a count when something waits for the owner's OK; and its hover card
 * (/buddy?peek=1) saying what it is doing, what it watches (when each was last checked, "Check
 * now") and its last few steps. Watching nothing, the card says so and offers "Watch my email".
 *
 * Why it exists: an owner who texts or emails Crawler a task needs to see, without opening
 * anything, that Crawler is alive and what it is doing, and the buddy must not get in the way.
 * The desktop app (buddy.rs) shows this page in a small transparent window and the card beside
 * it while the pointer rests on the worm. Both windows reach no app command; a link in the card
 * is a real navigation, which the app opens in the main window instead (to the waiting cards
 * when there are any). Dragging the worm moves the window, and the app slides it into the nearest
 * corner (data-tauri-drag-region, the only thing the window may ask the app for; it takes the
 * click too, which is why the links are in the card). Outside the app it is an ordinary page.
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
      <div className="buddy-peek-frame">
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
      </div>
    );
  }

  // Just the worm; the words are for screen readers (the card shows them on hover).
  return (
    <div className="buddy" data-state={status.state} data-tauri-drag-region="deep">
      <span className="buddy__worm">
        <Worm state={status.state} size={44} />
        {status.pending > 0 && (
          <span className="buddy-badge" aria-label={`${status.pending} waiting for your OK`}>
            {status.pending}
          </span>
        )}
      </span>
      <span className="sr-only" aria-live="polite">
        <span>{status.label}</span> <span>{status.headline}</span>
      </span>
    </div>
  );
}
