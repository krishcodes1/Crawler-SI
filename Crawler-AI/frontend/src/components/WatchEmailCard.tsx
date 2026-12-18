/**
 * The "Watch my email" card on the Connectors page: once Google is connected, one click has Crawler
 * do what emails from the owner's addresses ask (book a table, look something up) and reply.
 *
 * Why it exists: the email autopilot needs two switches and a trigger; an owner should not have to
 * find them. Turn on calls POST /triggers/email (the owner's click, never a chat tool), which turns
 * the switches on and makes or updates the one "Do what my emails ask" trigger. The buddy's
 * "Watch my email" opens /connectors?watch=email, which shows this card even after "Not now".
 */

import { useEffect, useRef, useState } from "react";
import { Mail, X } from "lucide-react";
import { listTriggers, watchMyEmail } from "@/services/api";
import type { Connector, TriggerItem } from "@/types";
import { ResultLine } from "@/components/FormFeedback";
import {
  errorText,
  inputCls,
  inputStyle,
  panelStyle,
  primaryCls,
  primaryStyle,
  secondaryCls,
  secondaryStyle,
} from "@/components/formStyles";

const DISMISSED = "crawler.watchEmail.notNow";
const ADDRESS = /^[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+$/;

function isWatch(t: TriggerItem): boolean {
  return t.source === "email.new" && t.filters?.autopilot === true;
}

export default function WatchEmailCard({ google, asked }: { google: Connector | null; asked: boolean }) {
  const [dismissed, setDismissed] = useState(() => localStorage.getItem(DISMISSED) === "1");
  const [watch, setWatch] = useState<TriggerItem | null>(null);
  const [senders, setSenders] = useState<string[]>([]);
  const [draft, setDraft] = useState("");
  const [book, setBook] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);
  const ref = useRef<HTMLElement>(null);

  useEffect(() => {
    let alive = true;
    Promise.resolve()
      .then(() => listTriggers())
      .then((all) => {
        const found = all.find(isWatch);
        if (!alive || !found) return;
        setWatch(found);
        setSenders(found.filters?.senders ?? []);
        setBook(found.autopilot === true);
      })
      .catch(() => {
        // Not knowing just shows the card as off; Turn on is idempotent.
      });
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    if (asked) ref.current?.scrollIntoView?.({ block: "center" });
  }, [asked]);

  if (dismissed && !asked) return null;
  if (!google && !asked) return null;

  const own = google && google.display_name.includes("@") ? google.display_name : "your Gmail address";
  const add = () => {
    const address = draft.trim().toLowerCase();
    if (!ADDRESS.test(address)) {
      setResult({ ok: false, text: "That doesn't look like an email address." });
      return;
    }
    setSenders((prev) => (prev.includes(address) ? prev : [...prev, address]));
    setDraft("");
    setResult(null);
  };
  const turnOn = async () => {
    setBusy(true);
    setResult(null);
    try {
      const saved = await watchMyEmail({ senders, book_without_asking: book });
      setWatch(saved);
      setSenders(saved.filters?.senders ?? senders);
      setResult({ ok: true, text: "On. Email me and I'll do it and reply. I check every minute." });
    } catch (err) {
      setResult({ ok: false, text: errorText(err, "Couldn't turn it on. Try again.") });
    } finally {
      setBusy(false);
    }
  };
  const notNow = () => {
    localStorage.setItem(DISMISSED, "1");
    setDismissed(true);
  };

  return (
    <section ref={ref} aria-labelledby="watch-email-title" className="rounded-[14px] p-5 space-y-3" style={panelStyle}>
      <h2 id="watch-email-title" className="h3 flex items-center gap-2" style={{ color: "var(--text-primary)" }}>
        <Mail className="w-5 h-5" aria-hidden /> Watch my email
      </h2>
      {!google ? (
        <p className="text-sm" style={{ color: "var(--text-secondary)" }}>
          Connect Google below first, then I can watch your email.
        </p>
      ) : (
        <>
          <p className="text-sm" style={{ color: "var(--text-secondary)" }}>
            {watch ? "I'm watching: " : ""}When you email me from{" "}
            <strong>{senders.length ? senders.join(", ") : own}</strong>, I'll do it and reply.
          </p>
          {senders.length > 0 && (
            <ul className="flex flex-wrap gap-2" aria-label="Addresses I answer">
              {senders.map((s) => (
                <li key={s} className="inline-flex items-center gap-1 px-2 py-1 rounded-[8px] text-sm" style={inputStyle}>
                  {s}
                  <button
                    type="button"
                    aria-label={`Remove ${s}`}
                    onClick={() => setSenders((prev) => prev.filter((x) => x !== s))}
                  >
                    <X className="w-3.5 h-3.5" aria-hidden />
                  </button>
                </li>
              ))}
            </ul>
          )}
          <div className="flex gap-2">
            <input
              type="email"
              aria-label="Add another address"
              placeholder="Add another address"
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  add();
                }
              }}
              className={inputCls}
              style={inputStyle}
            />
            <button type="button" onClick={add} className={secondaryCls} style={secondaryStyle}>
              Add
            </button>
          </div>
          <p className="text-xs" style={{ color: "var(--text-muted)" }}>
            Mail you send to yourself isn't picked up, so email me from another address.
          </p>
          <label className="flex items-center gap-2 text-sm" style={{ color: "var(--text-primary)" }}>
            <input type="checkbox" checked={book} onChange={(e) => setBook(e.target.checked)} />
            Book without asking (only when nothing has to be paid)
          </label>
          <div className="flex items-center gap-2">
            <button type="button" onClick={turnOn} disabled={busy} className={primaryCls} style={primaryStyle}>
              {watch ? "Save" : "Turn on"}
            </button>
            {!watch && (
              <button type="button" onClick={notNow} className={secondaryCls} style={secondaryStyle}>
                Not now
              </button>
            )}
          </div>
        </>
      )}
      {result && <ResultLine ok={result.ok}>{result.text}</ResultLine>}
    </section>
  );
}
