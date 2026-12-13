import Link from "next/link";
import { apiGet } from "@/lib/backend";
import type { AppState, Approval, Desk } from "@/lib/contracts";
import { Empty, ErrorNote, PnL, SidePill, StatusBadge, Stale, Timestamp } from "@/components/bits";
import { OperatorControls } from "@/components/OperatorControls";
import { DataHealthLive } from "@/components/DataHealth";
import { money, price, qty, usdc } from "@/lib/format";

export const dynamic = "force-dynamic";

export default async function DeskPage() {
  const [desk, approvals, state] = await Promise.all([
    apiGet<Desk>("/api/desk"),
    apiGet<{ approvals: Approval[] }>("/api/approvals?status=pending"),
    apiGet<AppState>("/api/state"),
  ]);

  return (
    <div>
      <h1>Desk</h1>
      {!desk.ok ? (
        <ErrorNote>Could not load the desk: {desk.error}</ErrorNote>
      ) : (
        <DeskBody desk={desk.data} />
      )}

      <DataHealthLive />

      <section>
        <h2>Pending approvals</h2>
        {!approvals.ok ? (
          <ErrorNote>Could not load approvals: {approvals.error}</ErrorNote>
        ) : approvals.data.approvals.length === 0 ? (
          <Empty>No pending tickets. A run that passes the gate in approval mode opens one.</Empty>
        ) : (
          <ul className="list">
            {approvals.data.approvals.map((a) => (
              <li key={a.intent_id}>
                <Link href={`/runs/${a.run_id}`}>
                  {a.symbol ?? "—"} · ticket {a.intent_id.slice(0, 8)} · open run
                </Link>{" "}
                <StatusBadge status={a.status} />
              </li>
            ))}
          </ul>
        )}
      </section>

      {state.ok ? <OperatorControls state={state.data} /> : (
        <ErrorNote>Operator controls need /api/state: {state.error}</ErrorNote>
      )}
    </div>
  );
}

function DeskBody({ desk }: { desk: Desk }) {
  return (
    <>
      <section className="equity">
        <h2>Equity</h2>
        <p>
          <b className="num">{desk.equity.value ? usdc(desk.equity.value) : "—"}</b>{" "}
          <span className="chip">source {desk.equity.source ?? "—"}</span>{" "}
          <Stale seconds={desk.stale_seconds} />
        </p>
        {desk.equity.note ? <p className="muted">{desk.equity.note}</p> : null}
        <p className="muted">
          snapshot as of <Timestamp iso={desk.updated_at} /> · network {desk.network}
        </p>
      </section>

      <section>
        <h2>Positions</h2>
        {desk.positions.length === 0 ? (
          <Empty>Flat — no positions on {desk.network}.</Empty>
        ) : (
          <table className="table">
            <caption>Signed size: positive = long, negative = short.</caption>
            <thead>
              <tr>
                <th scope="col">Symbol</th>
                <th scope="col">Side</th>
                <th scope="col">Size</th>
                <th scope="col">Entry</th>
                <th scope="col">Mark</th>
                <th scope="col">Liq.</th>
                <th scope="col">uPnL</th>
                <th scope="col">Funding paid</th>
                <th scope="col">Updated</th>
              </tr>
            </thead>
            <tbody>
              {desk.positions.map((p) => (
                <tr key={p.symbol}>
                  <td>{p.symbol}</td>
                  <td>
                    <SidePill side={Number(p.size) >= 0 ? "buy" : "sell"} />
                  </td>
                  <td className="num">{qty(Math.abs(Number(p.size)))}</td>
                  <td className="num">{price(p.entry_price)}</td>
                  <td className="num">{price(p.mark_price)}</td>
                  <td className="num">{price(p.liquidation_price)}</td>
                  <td>
                    <PnL value={p.unrealized_pnl} />
                  </td>
                  <td className="num">{money(p.funding_paid, 4)}</td>
                  <td>
                    <Timestamp iso={p.updated_at} relative />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section>
        <h2>Open orders</h2>
        {desk.orders.length === 0 ? (
          <Empty>No open orders on {desk.network}.</Empty>
        ) : (
          <table className="table">
            <thead>
              <tr>
                <th scope="col">Created</th>
                <th scope="col">Symbol</th>
                <th scope="col">Side</th>
                <th scope="col">Role</th>
                <th scope="col">Type</th>
                <th scope="col">Size</th>
                <th scope="col">Price / trigger</th>
                <th scope="col">Filled</th>
                <th scope="col">State</th>
                <th scope="col">cloid</th>
              </tr>
            </thead>
            <tbody>
              {desk.orders.map((o) => (
                <tr key={o.id}>
                  <td>
                    <Timestamp iso={o.created_at} />
                  </td>
                  <td>{o.symbol}</td>
                  <td>
                    <SidePill side={o.side} reduceOnly={o.reduce_only} />
                  </td>
                  <td>{o.order_role}</td>
                  <td>{o.order_type}</td>
                  <td className="num">{qty(o.size)}</td>
                  <td className="num">
                    {o.stop_price ? `trigger ${price(o.stop_price)}` : price(o.price)}
                  </td>
                  <td className="num">{o.filled_size ? qty(o.filled_size) : "—"}</td>
                  <td>
                    <StatusBadge status={o.state} />
                  </td>
                  <td className="num muted">{o.cloid.slice(0, 12)}…</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section>
        <h2>Fills</h2>
        {desk.fills.length === 0 ? (
          <Empty>No fills on {desk.network}.</Empty>
        ) : (
          <table className="table">
            <thead>
              <tr>
                <th scope="col">Time</th>
                <th scope="col">Symbol</th>
                <th scope="col">Price</th>
                <th scope="col">Size</th>
                <th scope="col">Fee</th>
                <th scope="col">Venue fill id</th>
              </tr>
            </thead>
            <tbody>
              {desk.fills.map((f) => (
                <tr key={`${f.venue_fill_id}`}>
                  <td>
                    <Timestamp iso={f.ts} />
                  </td>
                  <td>{f.symbol ?? "—"}</td>
                  <td className="num">{price(f.price)}</td>
                  <td className="num">{qty(f.size)}</td>
                  <td className="num">{money(f.fee_usd, 4)}</td>
                  <td className="num muted">{f.venue_fill_id}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
    </>
  );
}
