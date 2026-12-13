"use client";

// C6 chat copilot panel. Present on every screen; streams answers, shows the
// tool/source chips behind them, and turns a write INTENT into a confirm card.
// A typed "yes" is only a chat message: the card's Confirm button is the sole
// caller of the write proxy.
import { useEffect, useRef, useState } from "react";
import { utc } from "@/lib/format";
import type {
  ChatConfirm,
  ChatSource,
  ConfirmSummary,
} from "@/lib/contracts";

type Message = {
  id: number;
  role: "user" | "assistant";
  text: string;
  sources?: ChatSource[];
  tools?: string[];
  refusal?: string | null;
  error?: string;
};

const SOURCE_LINKS: Record<string, string> = {
  run: "/runs",
  position: "/desk",
  order: "/desk",
  fill: "/desk",
};

function sourceHref(s: ChatSource): string | null {
  if (s.kind === "run" || s.kind === "intent" || s.kind === "verdict") {
    // get_run cites the run id; only a run id is guaranteed to route.
    return s.kind === "run" ? `/runs/${s.id}` : null;
  }
  const base = SOURCE_LINKS[s.kind];
  return base ?? null;
}

function resultSummary(action: string, r: Record<string, unknown>): string {
  if (action === "kill_all") {
    return "Kill switch engaged — every new order on this network is blocked. " +
      "Open venue orders are unchanged (the operator kill with --apply cancels them).";
  }
  if (action === "start_run") return `Run ${String(r.run_id ?? "")} queued.`;
  if (action === "cut_position") {
    const reasons = Array.isArray(r.reasons) ? (r.reasons as string[]).join("; ") : "";
    if (r.ticket === "pending") {
      return `Gate ${String(r.verdict)}: a pending approval ticket was opened. No order ` +
        "was submitted; approve it on the desk to execute.";
    }
    if (r.ticket === "auto") return `Gate ${String(r.verdict)}; execution ${String(r.execution)}.`;
    return `Gate ${String(r.verdict)}; no ticket opened. ${reasons}`;
  }
  return "Done.";
}

export function ChatPanel() {
  const [open, setOpen] = useState(false);
  const [profile, setProfile] = useState<"free" | "paid">("free");
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState<ChatConfirm | null>(null);
  const [confirmBusy, setConfirmBusy] = useState(false);
  const [confirmError, setConfirmError] = useState<string | null>(null);
  const [connection, setConnection] = useState<"idle" | "streaming" | "disconnected">("idle");
  const [error, setError] = useState<string | null>(null);
  const nextId = useRef(1);

  function patchLast(fn: (m: Message) => Message) {
    setMessages((all) => {
      const copy = [...all];
      for (let i = copy.length - 1; i >= 0; i -= 1) {
        if (copy[i].role === "assistant") {
          copy[i] = fn(copy[i]);
          break;
        }
      }
      return copy;
    });
  }

  function handleFrame(frame: string) {
    let event = "";
    let data = "";
    for (const line of frame.split("\n")) {
      if (line.startsWith("event:")) event = line.slice(6).trim();
      else if (line.startsWith("data:")) data += line.slice(5).trim();
    }
    if (!event || !data) return;
    let payload: Record<string, unknown>;
    try {
      payload = JSON.parse(data) as Record<string, unknown>;
    } catch {
      return; // ignore a malformed frame, keep the stream
    }
    if (event === "token") {
      patchLast((m) => ({ ...m, text: m.text + String(payload.text ?? "") }));
    } else if (event === "tool") {
      patchLast((m) => ({ ...m, tools: [...(m.tools ?? []), String(payload.name ?? "")] }));
    } else if (event === "confirm_required") {
      setConfirm(payload as unknown as ChatConfirm);
    } else if (event === "error") {
      patchLast((m) => ({ ...m, error: String(payload.error ?? "error") }));
      setConnection("disconnected");
    } else if (event === "done") {
      const sources = (payload.sources as ChatSource[] | undefined) ?? [];
      const refusal = (payload.refusal as string | null | undefined) ?? null;
      patchLast((m) => ({
        ...m,
        text: (payload.answer as string | undefined) ?? m.text,
        sources,
        refusal,
      }));
      if (payload.confirm) setConfirm(payload.confirm as unknown as ChatConfirm);
    }
  }

  async function readStream(body: ReadableStream<Uint8Array>) {
    const reader = body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let idx = buffer.indexOf("\n\n");
      while (idx >= 0) {
        handleFrame(buffer.slice(0, idx));
        buffer = buffer.slice(idx + 2);
        idx = buffer.indexOf("\n\n");
      }
    }
  }

  async function send(event?: React.FormEvent) {
    event?.preventDefault();
    const text = input.trim();
    if (!text || busy) return;
    setInput("");
    setError(null);
    setBusy(true);
    setConnection("streaming");
    setMessages((all) => [
      ...all,
      { id: nextId.current++, role: "user", text },
      { id: nextId.current++, role: "assistant", text: "" },
    ]);
    try {
      const res = await fetch("/api/chat", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ message: text, model_profile: profile }),
      });
      if (res.status === 401) {
        patchLast((m) => ({ ...m, text: "Sign in to use the copilot." }));
        setConnection("idle");
        return;
      }
      if (!res.ok || !res.body) {
        patchLast((m) => ({
          ...m,
          text: `The copilot is unavailable (HTTP ${res.status}). No action was taken.`,
        }));
        setConnection("disconnected");
        return;
      }
      await readStream(res.body);
      setConnection("idle");
    } catch (e) {
      setConnection("disconnected");
      patchLast((m) => ({
        ...m,
        text: `${m.text}\nCopilot disconnected: ${e instanceof Error ? e.message : "network"}. ` +
          "No action was taken; the desk keeps its last known state.",
      }));
    } finally {
      setBusy(false);
    }
  }

  async function confirmAction() {
    if (!confirm || confirmBusy) return;
    setConfirmBusy(true);
    setConfirmError(null);
    const action = confirm.action;
    try {
      const res = await fetch("/api/actions/chat/confirm", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ confirm_id: confirm.confirm_id }),
      });
      const body = (await res.json().catch(() => ({}))) as Record<string, unknown>;
      if (!res.ok) {
        setConfirmError(String(body.error ?? `HTTP ${res.status}`));
        return;
      }
      const result = (body.result ?? {}) as Record<string, unknown>;
      setMessages((all) => [
        ...all,
        {
          id: nextId.current++,
          role: "assistant",
          text: `Confirmed ${action}. ${resultSummary(action, result)}`,
        },
      ]);
      setConfirm(null);
    } catch {
      setConfirmError("Confirm failed: the web server could not reach the API.");
    } finally {
      setConfirmBusy(false);
    }
  }

  return (
    <>
      {!open ? (
        <button className="chat-fab" type="button" onClick={() => setOpen(true)}>
          Copilot
        </button>
      ) : null}

      <aside
        className={open ? "chat-panel" : "chat-panel hidden"}
        aria-label="Copilot chat"
        aria-hidden={!open}
      >
        <header className="chat-head">
          <strong>Copilot</strong>
          <span className={`chat-conn chat-conn-${connection}`} role="status">
            {connection === "streaming"
              ? "thinking…"
              : connection === "disconnected"
                ? "disconnected — last known state"
                : "ready"}
          </span>
          <label className="chat-profile">
            model{" "}
            <select
              value={profile}
              onChange={(e) => setProfile(e.target.value === "paid" ? "paid" : "free")}
              aria-label="Chat model profile"
            >
              <option value="free">free</option>
              <option value="paid">paid</option>
            </select>
          </label>
          <button
            type="button"
            className="chat-close"
            onClick={() => setOpen(false)}
            aria-label="Close copilot"
          >
            ×
          </button>
        </header>

        <div className="chat-log" aria-live="polite">
          {messages.length === 0 ? (
            <p className="muted chat-empty">
              Ask about runs, positions, orders, fills, market data, limits, audit or
              latency. Writes become a confirm card; a typed “yes” never confirms.
            </p>
          ) : null}
          {messages.map((m) => (
            <div key={m.id} className={`chat-msg chat-${m.role}`}>
              <p className="chat-text">{m.text || (m.role === "assistant" ? "…" : "")}</p>
              {m.tools && m.tools.length > 0 ? (
                <div className="chat-chips" aria-label="Tools used">
                  {m.tools.map((t, i) => (
                    <span className="chip-src" key={`${t}-${i}`}>
                      tool:{t}
                    </span>
                  ))}
                </div>
              ) : null}
              {m.sources && m.sources.length > 0 ? (
                <div className="chat-chips" aria-label="Sources">
                  {m.sources.map((s) => {
                    const href = sourceHref(s);
                    return href ? (
                      <a
                        className="chip-src"
                        key={`${s.kind}-${s.id}`}
                        href={href}
                        title={s.label}
                      >
                        {s.kind}:{s.id.slice(0, 12)}
                      </a>
                    ) : (
                      <span className="chip-src" key={`${s.kind}-${s.id}`} title={s.label}>
                        {s.kind}:{s.id.slice(0, 12)}
                      </span>
                    );
                  })}
                </div>
              ) : null}
              {m.refusal ? (
                <p className="error-note chat-note">refused: {m.refusal}</p>
              ) : null}
              {m.error ? <p className="error-note chat-note">{m.error}</p> : null}
            </div>
          ))}
          {error ? <p className="error-note chat-note">{error}</p> : null}
        </div>

        <form className="chat-composer" onSubmit={send}>
          <textarea
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder="Ask the desk…"
            aria-label="Message the copilot"
            rows={2}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                void send();
              }
            }}
          />
          <button type="submit" disabled={busy || !input.trim()}>
            {busy ? "…" : "Send"}
          </button>
        </form>
        <p className="chat-foot muted">
          Read-only over stored rows. Writes need the confirm card below; chat cannot
          raise a limit, switch network or reveal a key.
        </p>
      </aside>

      {confirm ? (
        <ConfirmCard
          card={confirm}
          busy={confirmBusy}
          error={confirmError}
          onCancel={() => {
            setConfirm(null);
            setConfirmError(null);
            setMessages((all) => [
              ...all,
              {
                id: nextId.current++,
                role: "assistant",
                text: `Cancelled the ${confirm.action} card. Nothing was executed.`,
              },
            ]);
          }}
          onConfirm={confirmAction}
        />
      ) : null}
    </>
  );
}

export function ConfirmCard({
  card,
  busy,
  error,
  onConfirm,
  onCancel,
}: {
  card: ChatConfirm;
  busy: boolean;
  error: string | null;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const s: ConfirmSummary = card.summary;
  const dialog = useRef<HTMLDivElement>(null);

  // Modal keyboard contract: focus lands inside, Tab cycles inside, and closing
  // returns focus where it was. Without this, a keyboard user tabs into the page
  // behind the card and can reach Desk controls while a write is pending.
  useEffect(() => {
    const restore = document.activeElement as HTMLElement | null;
    const node = dialog.current;
    const focusables = () =>
      Array.from(
        node?.querySelectorAll<HTMLElement>(
          "button:not([disabled]), [href], input, select, textarea, [tabindex]:not([tabindex='-1'])",
        ) ?? [],
      );
    focusables()[0]?.focus();
    function onKey(event: KeyboardEvent) {
      if (event.key !== "Tab") return;
      const items = focusables();
      if (items.length === 0) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    }
    node?.addEventListener("keydown", onKey);
    return () => {
      node?.removeEventListener("keydown", onKey);
      restore?.focus?.();
    };
  }, []);

  const rows: [string, string | null][] = [
    ["Action", s.action],
    ["Network", s.network],
    ["Symbol", s.symbol ?? null],
    ["Model profile", s.model_profile ?? null],
    ["Side", s.side ?? null],
    ["Reduce-only", s.reduce_only ? "yes" : null],
    ["Fraction", s.fraction ?? null],
    ["Position size", s.position_size ?? null],
    ["Notional estimate", s.notional_estimate_usd ? `$${s.notional_estimate_usd}` : null],
    ["Card expires", utc(card.expires_at)],
  ];
  return (
    <div className="modal-backdrop" role="presentation">
      <div
        ref={dialog}
        className="confirm-card modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="confirm-title"
      >
        <h2 id="confirm-title">Confirm this action</h2>
        <dl className="confirm-rows">
          {rows
            .filter(([, v]) => v !== null && v !== "")
            .map(([k, v]) => (
              <div className="field" key={k}>
                <dt>{k}</dt>
                <dd className="num">{v}</dd>
              </div>
            ))}
        </dl>
        {s.effects ? <p className="confirm-effects">{s.effects}</p> : null}
        <p className="confirm-gate">
          <strong>The deterministic gate will check:</strong>{" "}
          {s.gate_checks.join(", ")}. No chat message can bypass or raise any of them.
        </p>
        {error ? (
          <p className="error-note" role="alert">
            {error}
          </p>
        ) : null}
        <div className="confirm-actions">
          <button type="button" className="danger" onClick={onConfirm} disabled={busy}>
            {busy ? "Executing…" : "Confirm"}
          </button>
          <button type="button" onClick={onCancel} disabled={busy}>
            Cancel
          </button>
        </div>
        <p className="muted confirm-hint">
          Typing “yes” in chat does not confirm. Only this button executes, through the
          operator-authorized route.
        </p>
      </div>
    </div>
  );
}
