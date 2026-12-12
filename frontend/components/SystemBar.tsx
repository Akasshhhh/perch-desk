// Persistent bar: network, model profile, kill switch, mainnet lock. Presentational
// so it renders in tests and never hides a failed state fetch.
import { ago, utc } from "@/lib/format";
import type { AppState } from "@/lib/contracts";

export function SystemBar({
  state,
  error,
  fetchedAt,
}: {
  state: AppState | null;
  error?: string;
  fetchedAt: string;
}) {
  const network = state?.network ?? null;
  return (
    <header className="topbar">
      {network === "mainnet" ? (
        <div className="banner-mainnet" role="alert">
          <strong>MAINNET — REAL FUNDS</strong> · every order passes the gate and needs an
          operator approval. Unlock window: {utc(state?.mainnet.unlocked_until ?? null)}.
        </div>
      ) : null}
      <div className="bar-row">
        <span className={`net net-${network ?? "unknown"}`}>
          {network === "mainnet"
            ? "NETWORK: MAINNET (REAL FUNDS)"
            : network === "testnet"
              ? "NETWORK: TESTNET (no real funds)"
              : network === "paper"
                ? "NETWORK: PAPER (simulated)"
                : "NETWORK: UNKNOWN — backend unreachable"}
        </span>
        <span className="chip">
          model profile <b>{state?.model_profile ?? "—"}</b>
        </span>
        <span className="chip">
          kill switch{" "}
          <b className={state?.kill_switch.engaged ? "kill-on" : "kill-off"}>
            {state ? (state.kill_switch.engaged ? "ENGAGED" : "ARMED") : "UNKNOWN"}
          </b>
        </span>
        <span className="chip">
          mainnet{" "}
          <b>
            {state
              ? state.mainnet.locked
                ? "LOCKED"
                : `UNLOCKED until ${utc(state.mainnet.unlocked_until)}`
              : "—"}
          </b>
        </span>
        <span className="chip muted" title={utc(state?.checked_at ?? fetchedAt)}>
          state {ago(state?.checked_at ?? fetchedAt)}
        </span>
      </div>
      {error ? (
        <p className="error-note" role="alert">
          {error} — showing last known state. Orders and approvals will fail until it
          recovers; the kill switch still reports its own status.
        </p>
      ) : null}
    </header>
  );
}
