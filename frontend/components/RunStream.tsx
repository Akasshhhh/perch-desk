"use client";

// Live run view. Events: stage, agent_delta, agent_done, intent, verdict, done,
// error. The stream is the source of truth while it is open; a refresh or a
// reconnect replays from persisted rows, so nothing is lost.
import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import type { AgentOutput, GateVerdict, OrderIntent, RunDetail, RunStatus } from "@/lib/contracts";
import { utc } from "@/lib/format";
import { ApprovalTicket } from "./ApprovalTicket";
import { Empty, ErrorNote, StatusBadge } from "./bits";

type Conn = "connecting" | "live" | "closed" | "error";

function headline(content: Record<string, unknown>): string {
  for (const key of ["summary", "action", "verdict", "stance", "rationale", "thesis"]) {
    const v = content?.[key];
    if (typeof v === "string" && v.trim()) return v;
  }
  return "";
}

function AgentCard({ output }: { output: AgentOutput }) {
  return (
    <article className="agent">
      <header>
        <b>{output.role}</b>
        <span className="chip">{output.stage}</span>
        <span className="chip muted">{output.model}</span>
        <span className="chip muted">
          {output.tokens_in}/{output.tokens_out} tok · ${output.cost_usd}
        </span>
      </header>
      <p className="agent-headline">{headline(output.content)}</p>
      <details>
        <summary>full report</summary>
        <pre>{JSON.stringify(output.content, null, 2)}</pre>
      </details>
    </article>
  );
}

export function RunStream({ runId, initial }: { runId: string; initial: RunDetail }) {
  const router = useRouter();
  const [outputs, setOutputs] = useState<AgentOutput[]>(initial.agent_outputs);
  const [intent, setIntent] = useState<OrderIntent | null>(initial.intent);
  const [verdict, setVerdict] = useState<GateVerdict | null>(initial.verdict);
  const [status, setStatus] = useState<RunStatus>(initial.run.status);
  const [done, setDone] = useState<{ status: string; error: string | null } | null>(
    ["completed", "no_trade", "failed", "budget_exceeded"].includes(initial.run.status)
      ? { status: initial.run.status, error: initial.run.error }
      : null,
  );
  const [conn, setConn] = useState<Conn>(
    ["completed", "no_trade", "failed", "budget_exceeded"].includes(initial.run.status)
      ? "closed"
      : "connecting",
  );
  const [streamError, setStreamError] = useState<string | null>(null);

  // A server refresh (after an approval decision) replaces the initial props.
  useEffect(() => {
    setOutputs(initial.agent_outputs);
    setIntent(initial.intent);
    setVerdict(initial.verdict);
    setStatus(initial.run.status);
  }, [initial]);

  useEffect(() => {
    const es = new EventSource(`/api/stream/${runId}`);
    const on = (name: string, fn: (data: any) => void) => {
      es.addEventListener(name, (event) => {
        const message = event as MessageEvent;
        if (!message.data) return;
        try {
          fn(JSON.parse(message.data));
        } catch {
          /* malformed frame: ignore, never crash the view */
        }
      });
    };

    es.onopen = () => setConn("live");
    on("stage", () => setConn("live"));
    on("agent_done", (output: AgentOutput) =>
      setOutputs((prev) => [...prev.filter((o) => o.id !== output.id), output]),
    );
    on("intent", (data: OrderIntent) => setIntent(data));
    on("verdict", (data: GateVerdict) => setVerdict(data));
    on("done", (data: { status: RunStatus; error: string | null }) => {
      setDone(data);
      setStatus(data.status);
      setConn("closed");
      es.close();
      router.refresh(); // pull the approval ticket the backend opened
    });
    on("error", (data: { error?: string }) => {
      if (data?.error) {
        setStreamError(data.error);
        setConn("closed");
        es.close();
      }
    });
    es.onerror = () => {
      setConn((prev) => (prev === "closed" ? prev : "error"));
      setStreamError((prev) => prev ?? "stream disconnected — retrying");
    };

    return () => es.close();
  }, [runId, router]);

  const sorted = [...outputs].sort((a, b) => a.created_at.localeCompare(b.created_at));
  const decisions = sorted.filter((o) => ["intent", "intent_edited", "intent_resized"].includes(o.stage));

  return (
    <div className="run">
      <section className="run-head">
        <h1>
          Run {runId.slice(0, 8)} · {initial.run.symbol}
        </h1>
        <StatusBadge status={status} />
        <span className="chip">network {initial.run.network}</span>
        <span className="chip">profile {initial.run.model_profile}</span>
        <span className="chip">as_of {utc(initial.run.as_of)}</span>
        <span className={`badge badge-conn-${conn}`} role="status">
          stream: {conn}
        </span>
      </section>

      {streamError ? (
        <ErrorNote>
          {streamError}. The last known state below is from persisted rows — reload to
          replay the full run.
        </ErrorNote>
      ) : null}

      <section aria-label="Agents">
        <h2>
          Agents <span className="muted">({sorted.length} stages persisted)</span>
        </h2>
        {sorted.length === 0 ? (
          <Empty>
            {done
              ? `No agent stages were persisted — this run ended ${done.status} before the first stage (see the error below).`
              : "Waiting for the first stage… stages appear as each one is persisted. A run takes a minute or two with the free model."}
          </Empty>
        ) : (
          <div className="agents">
            {sorted.filter((o) => !decisions.includes(o)).map((o) => (
              <AgentCard key={o.id} output={o} />
            ))}
          </div>
        )}
      </section>

      {intent ? (
        <ApprovalTicket
          intent={intent}
          verdict={verdict}
          approval={initial.approval}
          network={initial.run.network}
        />
      ) : (
        <section className="ticket">
          <h2>Trader output</h2>
          {/* An explicit no-trade is a real decision, not a broken ticket. */}
          {done && !intent ? (
            done.status === "no_trade" || done.status === "completed" ? (
              <p>
                No order intent: this run ended <b>{done.status}</b> with no trade. That is
                a valid outcome — nothing to approve.
              </p>
            ) : (
              <p>
                This run ended <b>{done.status}</b> before producing an intent — nothing to
                approve. The error is shown below.
              </p>
            )
          ) : (
            <Empty>No intent yet — the trader stage has not emitted one.</Empty>
          )}
        </section>
      )}

      {done?.error ? (
        <ErrorNote>
          run error: <code>{done.error}</code>
        </ErrorNote>
      ) : null}
    </div>
  );
}
