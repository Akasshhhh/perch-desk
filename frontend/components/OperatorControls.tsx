"use client";

// Operator-only writes: network switch, mainnet unlock (typed confirmation),
// lock now. Each posts through a Next route handler that adds the operator header
// server-side; the browser never holds it.
import { useState } from "react";
import { useRouter } from "next/navigation";
import type { AppState, Network } from "@/lib/contracts";
import { utc } from "@/lib/format";

export function OperatorControls({ state }: { state: AppState }) {
  const router = useRouter();
  const [network, setNetwork] = useState<Network>(state.network);
  const [confirm, setConfirm] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);

  async function post(path: string, body?: unknown, label?: string) {
    setBusy(path);
    setError(null);
    setNote(null);
    try {
      const res = await fetch(path, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(body ?? {}),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data.detail ?? data.error ?? `HTTP ${res.status}`);
        return;
      }
      setNote(`${label ?? "done"} — ${JSON.stringify(data)}`);
      setConfirm("");
      router.refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : "request failed");
    } finally {
      setBusy(null);
    }
  }

  return (
    <section className="operator" aria-label="Operator controls">
      <h2>Operator controls</h2>
      <p className="muted">
        Operator surface {state.operator_surface ? "enabled" : "disabled (no OPERATOR_PASSWORD set)"}.
        Mainnet {state.mainnet.locked ? "LOCKED" : `unlocked until ${utc(state.mainnet.unlocked_until)}`}.
      </p>

      <form
        className="inline"
        onSubmit={(e) => {
          e.preventDefault();
          post("/api/actions/network", { network }, `network set to ${network}`);
        }}
      >
        <fieldset>
          <legend>Active network</legend>
          {(["paper", "testnet", "mainnet"] as Network[]).map((n) => (
            <label key={n} className="radio">
              <input
                type="radio"
                name="network"
                value={n}
                checked={network === n}
                onChange={() => setNetwork(n)}
              />
              {n === "mainnet" ? "mainnet (real funds)" : n}
            </label>
          ))}
        </fieldset>
        <button type="submit" disabled={busy !== null || network === state.network}>
          {busy === "/api/actions/network" ? "switching…" : "Switch network"}
        </button>
      </form>
      {network === "mainnet" && state.mainnet.locked ? (
        <p className="muted">
          Switching to mainnet is blocked while locked — run the unlock below first; the
          backend refuses it too.
        </p>
      ) : null}

      <form
        className="inline"
        onSubmit={(e) => {
          e.preventDefault();
          post("/api/actions/mainnet/unlock", { confirm }, "mainnet unlock window opened");
        }}
      >
        <label htmlFor="unlock-confirm">
          Unlock mainnet (type <code>UNLOCK MAINNET</code>)
        </label>
        <input
          id="unlock-confirm"
          value={confirm}
          onChange={(e) => setConfirm(e.target.value)}
          autoComplete="off"
          placeholder="UNLOCK MAINNET"
        />
        <button type="submit" disabled={busy !== null || confirm !== "UNLOCK MAINNET"}>
          {busy === "/api/actions/mainnet/unlock" ? "unlocking…" : "Unlock (TTL window)"}
        </button>
      </form>

      <button
        type="button"
        className="secondary"
        onClick={() => post("/api/actions/mainnet/lock", {}, "mainnet locked")}
        disabled={busy !== null}
      >
        {busy === "/api/actions/mainnet/lock" ? "locking…" : "Lock mainnet now"}
      </button>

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
