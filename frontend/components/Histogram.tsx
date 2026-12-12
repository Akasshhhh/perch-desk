// Plain CSS bars — no chart dependency. p50/p95 are labelled from the server.
import type { LatencyBucket } from "@/lib/contracts";

export function Histogram({
  buckets,
  p50,
  p95,
  samples,
}: {
  buckets: LatencyBucket[];
  p50: number | null;
  p95: number | null;
  samples: number;
}) {
  const max = Math.max(1, ...buckets.map((b) => b.count));
  return (
    <figure className="histogram">
      <figcaption>
        Ack latency (gate mark → venue ack) · {samples} samples ·{" "}
        <b className="num">p50 {p50 ?? "—"} ms</b> · <b className="num">p95 {p95 ?? "—"} ms</b>
      </figcaption>
      {samples === 0 ? (
        <p className="empty">No fills yet, so no latency samples. Paper fills record them too.</p>
      ) : (
        <ul>
          {buckets.map((b) => (
            <li key={b.label}>
              <span className="bar-label num">{b.label}</span>
              <span className="bar-track">
                <span className="bar-fill" style={{ width: `${(b.count / max) * 100}%` }} />
              </span>
              <span className="bar-count num">{b.count}</span>
            </li>
          ))}
        </ul>
      )}
    </figure>
  );
}
