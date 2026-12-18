/**
 * Quick Ask's one-click next steps: each time the panel opens, up to three suggestions for the app
 * the user was in (POST /agent/suggest), shown as chips above the input. A chip only sends its text
 * as an ordinary chat message; nothing runs on its own.
 *
 * Why it exists: The desktop app hides and shows the same page rather than reloading it, so "the
 * panel opened" is the window coming back (focus / visibilitychange), and an answer that lands
 * after a newer open began is dropped.
 */

import { useEffect, useState } from "react";
import { Loader2 } from "lucide-react";
import { getSuggestions } from "@/services/api";

interface View {
  loading: boolean;
  suggestions: string[];
  reason: string | null;
}

const LOADING: View = { loading: true, suggestions: [], reason: null };
const EMPTY: View = { loading: false, suggestions: [], reason: null };
/** focus and visibilitychange both fire on one open. */
const SAME_OPEN_MS = 1500;

export default function QuickAskChips({
  disabled,
  sending,
  onPick,
}: {
  /** Nowhere to send yet (no thread, or a turn is running). */
  disabled: boolean;
  /** A turn started (typed or picked): the chips belonged to before it. */
  sending: boolean;
  onPick: (text: string) => void;
}) {
  const [view, setView] = useState<View>(LOADING);

  const [wasSending, setWasSending] = useState(sending);
  if (sending !== wasSending) {
    setWasSending(sending);
    if (sending) setView(EMPTY);
  }

  useEffect(() => {
    let alive = true;
    let asked = 0;
    let lastAsk = 0;
    const ask = () => {
      const id = ++asked;
      lastAsk = Date.now();
      getSuggestions()
        .then((r) => {
          if (alive && id === asked) {
            setView({ loading: false, suggestions: r.suggestions.slice(0, 3), reason: r.reason });
          }
        })
        .catch(() => {
          if (alive && id === asked) setView(EMPTY);
        });
    };
    const onShow = () => {
      if (document.visibilityState === "hidden" || Date.now() - lastAsk < SAME_OPEN_MS) return;
      setView(LOADING);
      ask();
    };
    ask();
    window.addEventListener("focus", onShow);
    document.addEventListener("visibilitychange", onShow);
    return () => {
      alive = false;
      window.removeEventListener("focus", onShow);
      document.removeEventListener("visibilitychange", onShow);
    };
  }, []);

  if (!view.loading && view.suggestions.length === 0 && !view.reason) return null;

  return (
    <div className="flex flex-wrap items-center gap-2 px-3 pt-2" aria-live="polite">
      {view.loading ? (
        <span className="inline-flex items-center gap-1.5 text-xs" style={{ color: "var(--text-muted)" }}>
          <Loader2 className="w-3 h-3 animate-spin" aria-hidden />
          Looking at what you were doing…
        </span>
      ) : view.suggestions.length > 0 ? (
        view.suggestions.map((text) => (
          <button
            key={text}
            type="button"
            disabled={disabled}
            onClick={() => {
              setView(EMPTY);
              onPick(text);
            }}
            className="rounded-full px-3 py-1.5 text-xs font-medium disabled:opacity-50"
            style={{
              background: "var(--claw-surface)",
              border: "1px solid var(--claw-border)",
              color: "var(--text-primary)",
            }}
          >
            {text}
          </button>
        ))
      ) : (
        <span className="text-xs" style={{ color: "var(--text-muted)" }}>
          {view.reason}
        </span>
      )}
    </div>
  );
}
