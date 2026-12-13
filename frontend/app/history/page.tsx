import { apiGet } from "@/lib/backend";
import type { History } from "@/lib/contracts";
import { Empty, ErrorNote, SidePill, StatusBadge, Timestamp } from "@/components/bits";
import { Histogram } from "@/components/Histogram";
import { DataHealthLive } from "@/components/DataHealth";
import { money, signedUsd } from "@/lib/format";

export const dynamic = "force-dynamic";

export default async function HistoryPage() {
  const res = await apiGet<History>("/api/history?limit=50");
  if (!res.ok) {
    return (
      <div>
        <h1>History</h1>
        <ErrorNote>Could not load history: {res.error}</ErrorNote>
      </div>
    );
  }
  const h = res.data;
  const failedChecks = h.runs.filter((r) => r.status === "failed").length;

  return (
    <div>
      <h1>History</h1>
      <p className="muted">
        network {h.network} · runs {h.cost.runs} · failed {failedChecks} · total LLM spend{" "}
        <b className="num">{money(h.cost.total_usd, 4)}</b> · average per run{" "}
        <b className="num">{money(h.cost.avg_usd, 4)}</b>
      </p>

      <DataHealthLive />

      <section>
        <h2>Latency</h2>
        <Histogram
          buckets={h.latency.buckets}
          p50={h.latency.p50_ms}
          p95={h.latency.p95_ms}
          samples={h.latency.samples}
        />
      </section>

      <section>
        <h2>Cost per run</h2>
        {h.cost.per_run.length === 0 ? (
          <Empty>No runs yet.</Empty>
        ) : (
          <table className="table">
            <thead>
              <tr>
                <th scope="col">Started</th>
                <th scope="col">Symbol</th>
                <th scope="col">Status</th>
                <th scope="col">Cost</th>
              </tr>
            </thead>
            <tbody>
              {h.cost.per_run.map((r) => (
                <tr key={r.run_id}>
                  <td>
                    <Timestamp iso={r.started_at} />
                  </td>
                  <td>{r.symbol}</td>
                  <td>
                    <StatusBadge status={r.status} />
                  </td>
                  <td className="num">{money(r.cost_usd, 4)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section>
        <h2>Decisions</h2>
        {h.decisions.length === 0 ? (
          <Empty>No decisions scored yet.</Empty>
        ) : (
          <table className="table">
            <thead>
              <tr>
                <th scope="col">Run</th>
                <th scope="col">Action</th>
                <th scope="col">Approved</th>
                <th scope="col">Notional</th>
                <th scope="col">Horizon</th>
                <th scope="col">PnL</th>
                <th scope="col">Fees</th>
                <th scope="col">Funding</th>
                <th scope="col">Scored</th>
              </tr>
            </thead>
            <tbody>
              {h.decisions.map((d) => (
                <tr key={d.id}>
                  <td className="num">{d.run_id.slice(0, 8)}</td>
                  <td>{d.action}</td>
                  <td>{d.approved ? "yes" : "no"}</td>
                  <td className="num">{d.final_notional ? `$${d.final_notional}` : "—"}</td>
                  <td className="num">{d.horizon_h}h</td>
                  <td className="num">{signedUsd(d.pnl_usd)}</td>
                  <td className="num">{money(d.fees_usd, 4)}</td>
                  <td className="num">{money(d.funding_usd, 4)}</td>
                  <td>
                    <Timestamp iso={d.scored_at} relative />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section>
        <h2>Orders</h2>
        {h.orders.length === 0 ? (
          <Empty>No orders on {h.network}.</Empty>
        ) : (
          <table className="table">
            <thead>
              <tr>
                <th scope="col">Created</th>
                <th scope="col">Symbol</th>
                <th scope="col">Side</th>
                <th scope="col">Role</th>
                <th scope="col">State</th>
                <th scope="col">Size</th>
                <th scope="col">Latency</th>
              </tr>
            </thead>
            <tbody>
              {h.orders.map((o) => (
                <tr key={o.id}>
                  <td>
                    <Timestamp iso={o.created_at} />
                  </td>
                  <td>{o.symbol}</td>
                  <td>
                    <SidePill side={o.side} />
                  </td>
                  <td>{o.order_role}</td>
                  <td>
                    <StatusBadge status={o.state} />
                  </td>
                  <td className="num">{o.size}</td>
                  <td className="num">{o.latency_ms === null ? "—" : `${o.latency_ms} ms`}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section>
        <h2>Audit trail</h2>
        <p className="muted">
          Append-only: entries are never edited or deleted. Newest first, {h.audit.length} rows.
        </p>
        {h.audit.length === 0 ? (
          <Empty>Nothing audited yet.</Empty>
        ) : (
          <table className="table">
            <thead>
              <tr>
                <th scope="col">Time (UTC)</th>
                <th scope="col">Actor</th>
                <th scope="col">Type</th>
                <th scope="col">Action</th>
                <th scope="col">Network</th>
                <th scope="col">Ids</th>
              </tr>
            </thead>
            <tbody>
              {h.audit.map((a) => (
                <tr key={a.id}>
                  <td>
                    <Timestamp iso={a.ts} />
                  </td>
                  <td>{a.actor}</td>
                  <td>{a.actor_type}</td>
                  <td>{a.action}</td>
                  <td>{a.network ?? "—"}</td>
                  <td className="num muted">
                    {a.run_id ? `run ${a.run_id.slice(0, 8)}` : ""}
                    {a.order_id ? ` order ${a.order_id.slice(0, 8)}` : ""}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
    </div>
  );
}
