"use client";

// Start a run. The POST goes through /api/actions/runs (operator header added
// server-side) and the response's run id drives the redirect to the live view.
import { useState } from "react";
import { useRouter } from "next/navigation";

export function RunLauncher({ profile }: { profile: string }) {
  const router = useRouter();
  const [symbol, setSymbol] = useState<"BTC" | "ETH" | "SOL">("BTC");
  const [modelProfile, setModelProfile] = useState(profile);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const res = await fetch("/api/actions/runs", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ symbol, model_profile: modelProfile }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.run_id) {
        setError(data.detail ?? data.error ?? `HTTP ${res.status}`);
        return;
      }
      router.push(`/runs/${data.run_id}`);
    } catch (e) {
      setError(e instanceof Error ? e.message : "request failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="inline launcher" onSubmit={submit}>
      <label htmlFor="run-symbol">Symbol</label>
      <select
        id="run-symbol"
        value={symbol}
        onChange={(e) => setSymbol(e.target.value as "BTC" | "ETH" | "SOL")}
      >
        <option value="BTC">BTC</option>
        <option value="ETH">ETH</option>
        <option value="SOL">SOL</option>
      </select>
      <label htmlFor="run-profile">Model profile</label>
      <select
        id="run-profile"
        value={modelProfile}
        onChange={(e) => setModelProfile(e.target.value)}
      >
        <option value="free">free</option>
        <option value="paid">paid</option>
      </select>
      <button type="submit" disabled={busy}>
        {busy ? "starting…" : "Run analysis"}
      </button>
      {error ? (
        <span className="error-note" role="alert">
          {error}
        </span>
      ) : null}
    </form>
  );
}
