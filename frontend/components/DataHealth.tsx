// C1 data health surfaced in the UI: gaps and staleness per symbol × channel,
// straight from `GET /api/data-health`. Server component (no hooks) so the panel
// renders on the server and the pure part is testable from a fixture.
import { apiGet } from "@/lib/backend";
import type { DataHealthRow } from "@/lib/contracts";
import { Empty, ErrorNote, Timestamp } from "@/components/bits";

/** Expected cadence per channel (mirrors backend/app/datahealth.py). */
const EXPECTED_S: Record<string, number> = {
  candles: 3600,
  funding: 3600,
  mark: 900,
  oi: 900,
  book: 900,
};

function ageSeconds(row: DataHealthRow): number | null {
  if (!row.last_ts) return null;
  const s = Math.round(
    (new Date(row.checked_at).getTime() - new Date(row.last_ts).getTime()) / 1000,
  );
  return Number.isFinite(s) ? Math.max(0, s) : null;
}

function ageLabel(seconds: number | null): string {
  if (seconds === null) return "never";
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`;
  if (seconds < 86400) return `${(seconds / 3600).toFixed(1)}h`;
  return `${Math.round(seconds / 86400)}d`;
}

/** Staleness is never colour alone: the row says STALE or fresh, and the gap is text. */
export function DataHealth({ rows }: { rows: DataHealthRow[] }) {
  const stale = rows.filter((r) => r.stale);
  const gappy = rows.filter(
    (r) => r.gap_seconds > (EXPECTED_S[r.channel] ?? 3600) * 1.5,
  );

  return (
    <section>
      <h2>Data health</h2>
      {rows.length === 0 ? (
        <Empty>
          No health rows yet. Every (symbol, channel) is checked on read — run the
          backfill or wait for the live feed.
        </Empty>
      ) : (
        <>
          <p className="health-summary" role="status">
            {stale.length === 0 && gappy.length === 0 ? (
              <span className="badge badge-ok">
                feed healthy · {rows.length} channels checked
              </span>
            ) : null}
            {stale.map((r) => (
              <span className="badge badge-stale" key={`${r.symbol}-${r.channel}`}>
                STALE · {r.symbol} {r.channel} · {ageLabel(ageSeconds(r))} old
              </span>
            ))}
            {gappy.map((r) => (
              <span className="badge badge-no_trade" key={`gap-${r.symbol}-${r.channel}`}>
                GAP · {r.symbol} {r.channel} · {ageLabel(r.gap_seconds)} between rows
              </span>
            ))}
          </p>
          <table className="table">
            <caption>
              Stale = last row older than the channel&apos;s freshness budget at check
              time. Age is measured to the check, not the wall clock.
            </caption>
            <thead>
              <tr>
                <th scope="col">Symbol</th>
                <th scope="col">Channel</th>
                <th scope="col">Last row (UTC)</th>
                <th scope="col">Age</th>
                <th scope="col">Largest gap</th>
                <th scope="col">Status</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={`${r.venue}-${r.symbol}-${r.channel}`}>
                  <td>{r.symbol}</td>
                  <td>{r.channel}</td>
                  <td>
                    <Timestamp iso={r.last_ts} />
                  </td>
                  <td className="num">{ageLabel(ageSeconds(r))}</td>
                  <td className="num">
                    {r.channel === "candles" || r.channel === "funding"
                      ? ageLabel(r.gap_seconds)
                      : "—"}
                  </td>
                  <td>
                    <span className={r.stale ? "badge badge-stale" : "badge badge-ok"}>
                      {r.stale ? "STALE" : "fresh"}
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </section>
  );
}

/** Live panel: fetches the health rows and renders them. Never blocks the page —
 *  a slow/down API shows one honest line, the rest of the desk still renders. */
export async function DataHealthLive() {
  const res = await apiGet<DataHealthRow[]>("/api/data-health", 3000);
  if (!res.ok) {
    return (
      <section>
        <h2>Data health</h2>
        <ErrorNote>Could not check data health: {res.error}</ErrorNote>
      </section>
    );
  }
  return <DataHealth rows={res.data} />;
}
