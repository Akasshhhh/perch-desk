"use client";

// Kill switch: engage needs a reason, re-arm needs a reason, both are operator
// writes. It refreshes from /api/state on its own timer, so it keeps working when
// the run stream is down.
import { useEffect, useState } from "react";
import { ago, utc } from "@/lib/format";
import type { AppState, KillSwitchState, Network } from "@/lib/contracts";

export function KillSwitch({
  initial,
  network,
  initialCheckedAt,
}: {
  initial: KillSwitchState | null;
  network: Network | null;
  initialCheckedAt: string;
}) {
  const [ks, setKs] = useState<KillSwitchState | null>(initial);
  const [checkedAt, setCheckedAt] = useState(initialCheckedAt);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState<"engage" | "re-arm" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);

  useEffect(() => {
    const timer = setInterval(async () => {
      try {
        const res = await fetch("/api/state", { cache: "no-store" });
        if (res.ok) {
          const data: AppState = await res.json();
          setKs(data.kill_switch);
          setCheckedAt(data.checked_at);
        }
      } catch {
        /* keep the last known state; the age in the UI tells the truth */
      }
    }, 15000);
    return () => clearInterval(timer);
  }, []);

  const engaged = Boolean(ks?.engaged);
  const action = engaged ? "re-arm" : "engage";
  const ready = reason.trim().length >= 3 && busy === null;

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (!ready) return;
    setBusy(action);
    setError(null);
    setNote(null);
    try {
      const res = await fetch("/api/actions/kill-switch", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ engage: !engaged, flatten: false, reason: reason.trim() }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(body.detail ?? `HTTP ${res.status}`);
        return;
      }
      setKs(body as KillSwitchState);
      setCheckedAt(new Date().toISOString());
      setReason("");
      setNote(engaged ? "re-armed — new orders allowed" : "engaged — new orders blocked");
    } catch (e) {
      setError(e instanceof Error ? e.message : "request failed");
    } finally {
      setBusy(null);
    }
  }

  return (
    <section className="kill" aria-label="Kill switch">
      <p className="kill-state">
        <strong className={engaged ? "kill-on" : "kill-off"} role="status">
          {ks
            ? engaged
              ? "KILL SWITCH ENGAGED — new orders blocked"
              : "KILL SWITCH ARMED — orders allowed"
            : "KILL SWITCH STATE UNKNOWN"}
        </strong>
        <span className="muted">
          {" "}
          network <b>{network ?? "unknown"}</b> · last known {ago(checkedAt)} (
          {utc(checkedAt)})
        </span>
        {engaged && ks ? (
          <span className="muted">
            {" "}
            · reason: {ks.reason ?? "—"} · engaged {utc(ks.engaged_at)} by{" "}
            {ks.engaged_by ?? "—"}
          </span>
        ) : null}
      </p>
      <form className="kill-form" onSubmit={submit}>
        <label htmlFor="kill-reason">Reason (required, audited)</label>
        <input
          id="kill-reason"
          name="reason"
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          placeholder={`why ${action}? min 3 characters`}
          autoComplete="off"
        />
        <button type="submit" disabled={!ready}>
          {busy ? `${action}…` : engaged ? "Re-arm" : "Engage kill switch"}
        </button>
      </form>
      {note ? (
        <p className="ok-note" role="status">
          {note}
        </p>
      ) : null}
      {error ? (
        <p className="error-note" role="alert">
          {error}
        </p>
      ) : null}
    </section>
  );
}
