/**
 * TouchIdSettings: the owner's Settings ▸ Account switch for signing in with this Mac's Touch ID.
 *
 * Why it exists: turning it on adds a way into the account, so it asks for the password once.
 * Renders nothing where Touch ID can't work: another device, or a Mac without a sensor.
 */

import { useEffect, useId, useState, type FormEvent } from "react";
import { ResultLine } from "@/components/FormFeedback";
import {
  errorText,
  inputCls,
  inputStyle,
  labelCls,
  panelStyle,
  primaryCls,
  primaryStyle,
  secondaryCls,
  secondaryStyle,
} from "@/components/formStyles";
import { disableTouchId, enableTouchId, getTouchIdStatus } from "@/services/api";
import type { TouchIdStatus } from "@/types";

export default function TouchIdSettings() {
  const passwordId = useId();
  const [touchId, setTouchId] = useState<TouchIdStatus | null>(null);
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);

  useEffect(() => {
    let cancelled = false;
    getTouchIdStatus()
      .then((s) => {
        if (!cancelled) setTouchId(s);
      })
      .catch(() => {
        // Unknown reads as unavailable.
      });
    return () => {
      cancelled = true;
    };
  }, []);

  if (!touchId?.available) return null;

  const change = async (e: FormEvent) => {
    e.preventDefault();
    const enabled = !touchId.enabled;
    setBusy(true);
    setResult(null);
    try {
      await (enabled ? enableTouchId(password) : disableTouchId());
      setTouchId({ ...touchId, enabled });
      setPassword("");
      setResult({ ok: true, text: enabled ? "Touch ID sign-in is on" : "Touch ID sign-in is off" });
    } catch (err) {
      setResult({ ok: false, text: errorText(err, "That didn't save. Try again.") });
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="rounded-[14px] p-6" style={panelStyle}>
      <div className="eyebrow mb-1">Security</div>
      <h2 className="mb-1">Touch ID</h2>
      <p className="text-sm mb-4" style={{ color: "var(--text-muted)" }}>
        Sign in on this Mac with your fingerprint. Any fingerprint saved on this Mac works. Your
        password still works too.
      </p>
      <form onSubmit={change} className="space-y-4">
        {!touchId.enabled && (
          <div>
            <label htmlFor={passwordId} className={labelCls}>
              Your password, to turn it on
            </label>
            <input
              id={passwordId}
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className={inputCls}
              style={inputStyle}
              required
            />
          </div>
        )}
        <div className="flex items-center gap-3">
          <button
            type="submit"
            disabled={busy}
            className={touchId.enabled ? secondaryCls : primaryCls}
            style={touchId.enabled ? secondaryStyle : primaryStyle}
          >
            {touchId.enabled ? "Turn off Touch ID" : "Turn on Touch ID"}
          </button>
          {result && <ResultLine ok={result.ok}>{result.text}</ResultLine>}
        </div>
      </form>
    </section>
  );
}
