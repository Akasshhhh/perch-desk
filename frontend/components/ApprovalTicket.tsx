"use client";

// The approval ticket: intent, evidence, one line per gate check, then
// approve / reject / edit-size. An edit posts the new notional and the backend
// re-gates it into a NEW pending ticket — the UI never claims a limit was raised.
import { useState } from "react";
import { useRouter } from "next/navigation";
import type {
  Approval,
  ExecutionResult,
  GateVerdict,
  Network,
  OrderIntent,
} from "@/lib/contracts";
import { price, qty, utc } from "@/lib/format";

function executionResult(ex: ExecutionResult): { text: string; error: boolean } {
  if (ex.status === "executed") {
    const bits = [ex.state ?? "accepted"];
    if (ex.filled_size) bits.push(`${ex.filled_size} filled`);
    if (ex.avg_price) bits.push(`@ ${ex.avg_price}`);
    if (ex.latency_ms != null) bits.push(`${ex.latency_ms} ms`);
    if (ex.stop_order_id) bits.push("protective stop resting");
    return { text: `approved — executed: ${bits.join(" · ")}`, error: false };
  }
  if (ex.status === "noop") {
    return { text: `approved — execution no-op: ${ex.reason ?? "already handled"}`, error: false };
  }
  const label = ex.status === "refused" ? "refused" : ex.status;
  return {
    text: `approved, but execution ${label}: ${ex.reason ?? "no reason given"}`,
    error: true,
  };
}

function Row({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="field">
      <dt>{label}</dt>
      <dd className="num">{value}</dd>
    </div>
  );
}

export function ApprovalTicket({
  intent,
  verdict,
  approval,
  network,
}: {
  intent: OrderIntent;
  verdict: GateVerdict | null;
  approval: Approval | null;
  network: Network;
}) {
  const router = useRouter();
  const [notional, setNotional] = useState(intent.notional_usd);
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);

  const pending = approval?.status === "pending";
  const failed = verdict ? verdict.checks.filter((c) => !c.ok) : [];

  async function decide(action: "approve" | "reject" | "edit") {
    setBusy(action);
    setError(null);
    setNote(null);
    const body: Record<string, unknown> = { action };
    if (action === "edit") body.notional = notional;
    try {
      const res = await fetch(`/api/actions/approvals/${intent.intent_id}`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data.detail ?? data.error ?? `HTTP ${res.status}`);
        return;
      }
      setEditing(false);
      const execution = data.execution as ExecutionResult | undefined;
      if (action === "approve" && execution) {
        const result = executionResult(execution);
        if (result.error) setError(result.text);
        else setNote(result.text);
      } else {
        setNote(
          action === "edit"
            ? "edit submitted — the gate re-ran; a new ticket appears if it passed"
            : action === "approve"
              ? "approved — execution not enabled on this server"
              : "rejected",
        );
      }
      router.refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : "request failed");
    } finally {
      setBusy(null);
    }
  }

  return (
    <section className="ticket" aria-label="Approval ticket">
      <header className="ticket-head">
        <h2>Approval ticket</h2>
        <span className={`badge badge-${approval?.status ?? "none"}`}>
          {approval ? approval.status.toUpperCase() : "NO TICKET"}
        </span>
        <span className="chip">network {network}</span>
        {verdict ? (
          <span className={verdict.verdict === "pass" ? "badge badge-ok" : "badge badge-reject"}>
            gate {verdict.verdict}
          </span>
        ) : null}
      </header>

      <dl className="grid">
        <Row label="Symbol" value={intent.symbol} />
        <Row label="Side" value={intent.side === "buy" ? "LONG · BUY" : "SHORT · SELL"} />
        <Row label="Notional" value={`$${intent.notional_usd}`} />
        <Row label="Order type" value={`${intent.order_type} · ${intent.time_in_force}`} />
        <Row label="Limit price" value={intent.limit_price ? price(intent.limit_price) : "market"} />
        <Row label="Leverage" value={`${intent.leverage}×`} />
        <Row label="Stop loss" value={price(intent.stop_loss)} />
        <Row label="Take profit" value={intent.take_profit ? price(intent.take_profit) : "none"} />
        <Row label="Reduce-only" value={intent.reduce_only ? "yes" : "no"} />
        <Row label="Intent as_of" value={utc(intent.as_of)} />
        <Row label="Gate mark" value={verdict?.mark_price ? price(verdict.mark_price) : "—"} />
        <Row label="Gate data ts" value={utc(verdict?.data_ts ?? null)} />
      </dl>

      <div className="evidence">
        <h3>Evidence</h3>
        <p>
          <b>Thesis:</b> {intent.thesis}
        </p>
        <p>
          <b>Invalidation:</b> {intent.invalidation}
        </p>
        {verdict?.reasons.length ? (
          <p className="error-note">Gate reasons: {verdict.reasons.join("; ")}</p>
        ) : null}
        {failed.length ? (
          <p className="error-note">
            {failed.length} check{failed.length === 1 ? "" : "s"} failed — shown verbatim above.
          </p>
        ) : null}
      </div>

      <table className="checks">
        <caption>
          Gate checks (verbatim, {verdict?.checks.length ?? 0} total · mode{" "}
          {verdict?.mode ?? "—"})
        </caption>
        <thead>
          <tr>
            <th scope="col">Check</th>
            <th scope="col">Result</th>
            <th scope="col">Observed</th>
            <th scope="col">Limit</th>
            <th scope="col">Reason</th>
          </tr>
        </thead>
        <tbody>
          {(verdict?.checks ?? []).map((c) => (
            <tr key={c.name} className={c.ok ? "" : "row-fail"}>
              <td>{c.name}</td>
              <td>
                <b>{c.ok ? "PASS" : "FAIL"}</b>
              </td>
              <td className="num">{c.observed}</td>
              <td className="num">{c.limit}</td>
              <td>{c.reason ?? "—"}</td>
            </tr>
          ))}
          {!verdict ? (
            <tr>
              <td colSpan={5}>no gate verdict stored for this intent</td>
            </tr>
          ) : null}
        </tbody>
      </table>

      <div className="ticket-actions">
        <button type="button" onClick={() => decide("approve")} disabled={!pending || busy !== null}>
          {busy === "approve" ? "approving…" : "Approve"}
        </button>
        <button
          type="button"
          className="danger"
          onClick={() => decide("reject")}
          disabled={!pending || busy !== null}
        >
          {busy === "reject" ? "rejecting…" : "Reject"}
        </button>
        <button
          type="button"
          className="secondary"
          onClick={() => setEditing((v) => !v)}
          disabled={!pending || busy !== null}
          aria-expanded={editing}
        >
          Edit size
        </button>
      </div>

      {editing ? (
        <form
          className="edit-form"
          onSubmit={(e) => {
            e.preventDefault();
            decide("edit");
          }}
        >
          <label htmlFor="edit-notional">New notional (USD)</label>
          <input
            id="edit-notional"
            inputMode="decimal"
            value={notional}
            onChange={(e) => setNotional(e.target.value)}
            aria-describedby="edit-help"
          />
          <button type="submit" disabled={busy !== null || notional.trim() === ""}>
            {busy === "edit" ? "re-gating…" : "Submit edit (re-gates)"}
          </button>
          <p id="edit-help" className="muted">
            An edit re-runs the gate against config and opens a new pending ticket — it can
            never raise a limit. Current size {qty(intent.notional_usd, 2)} USD.
          </p>
        </form>
      ) : null}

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
