import Link from "next/link";
import { apiGet } from "@/lib/backend";
import type { AppState, Run } from "@/lib/contracts";
import { Empty, ErrorNote, StatusBadge, Timestamp } from "@/components/bits";
import { RunLauncher } from "@/components/RunLauncher";
import { money } from "@/lib/format";

export const dynamic = "force-dynamic";

export default async function RunsPage() {
  const [runs, state] = await Promise.all([
    apiGet<{ runs: Run[] }>("/api/runs?limit=50"),
    apiGet<AppState>("/api/state"),
  ]);
  const rows = runs.ok ? runs.data.runs : [];
  const profile = state.ok ? state.data.model_profile : "free";

  return (
    <div>
      <h1>Runs</h1>
      <p className="muted">
        One run = one analysis → typed intent (or explicit no-trade) → deterministic gate.
        A queued run and its live stream appear below; free-model runs take a minute or two.
      </p>
      <RunLauncher profile={profile} />

      {!runs.ok ? (
        <ErrorNote>
          Could not load runs: {runs.error}.{" "}
          {runs.status ? "Refresh once the API is up." : ""}
        </ErrorNote>
      ) : rows.length === 0 ? (
        <Empty>
          No runs yet. Start one with <b>Run analysis</b> — paper venue and the free model
          profile are the defaults, so no venue key is needed.
        </Empty>
      ) : (
        <table className="table">
          <caption>
            {rows.length} run{rows.length === 1 ? "" : "s"} · newest first
          </caption>
          <thead>
            <tr>
              <th scope="col">Started</th>
              <th scope="col">Symbol</th>
              <th scope="col">Status</th>
              <th scope="col">Network</th>
              <th scope="col">Profile</th>
              <th scope="col">Chop</th>
              <th scope="col">Cost</th>
              <th scope="col">Run</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((run) => (
              <tr key={run.id}>
                <td>
                  <Timestamp iso={run.started_at} />
                </td>
                <td>{run.symbol}</td>
                <td>
                  <StatusBadge status={run.status} />
                  {run.error ? <span className="muted"> · {run.error.slice(0, 60)}</span> : null}
                </td>
                <td>{run.network}</td>
                <td>{run.model_profile}</td>
                <td className="num">{run.chop_score ?? "—"}</td>
                <td className="num">{money(run.cost_usd, 4)}</td>
                <td>
                  <Link href={`/runs/${run.id}`}>open {run.id.slice(0, 8)}</Link>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
