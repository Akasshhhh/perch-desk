"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";

export default function LoginPage() {
  const router = useRouter();
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const res = await fetch("/api/session", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ password }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data.error ?? `HTTP ${res.status}`);
        return;
      }
      router.replace("/runs");
      router.refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : "request failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="login">
      <h1>Perp Desk — operator sign-in</h1>
      <p className="muted">
        One operator session. The password is checked by the backend and stored only as
        an httpOnly cookie; it is never put in a client-side variable.
      </p>
      <form onSubmit={submit}>
        <label htmlFor="operator-password">Operator password</label>
        <input
          id="operator-password"
          type="password"
          autoComplete="current-password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          required
        />
        <button type="submit" disabled={busy || password === ""}>
          {busy ? "signing in…" : "Sign in"}
        </button>
        {error ? (
          <p className="error-note" role="alert">
            {error}
          </p>
        ) : null}
      </form>
      <p className="muted">
        Local default: <code>change-me</code> from <code>.env.example</code>. Set{" "}
        <code>OPERATOR_PASSWORD</code> to anything else for a real deployment.
      </p>
    </section>
  );
}
