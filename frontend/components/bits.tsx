// Small presentational atoms. No hooks, so they render in tests and on the server.
import { ago, price, qty, sideLabel, signClass, signedUsd, utc } from "@/lib/format";

export function SidePill({ side, reduceOnly }: { side: string; reduceOnly?: boolean }) {
  const long = side === "buy";
  return (
    <span className={`side ${long ? "side-long" : "side-short"}`}>
      {sideLabel(side)}
      {reduceOnly ? <span className="side-flag"> · reduce-only</span> : null}
    </span>
  );
}

/** PnL is never colour alone: the sign and the word are always present. */
export function PnL({
  value,
  label = "uPnL",
}: {
  value: string | number | null | undefined;
  label?: string;
}) {
  const n = Number(value);
  const word = !Number.isFinite(n) || n === 0 ? "flat" : n > 0 ? "gain" : "loss";
  return (
    <span className="pnl-wrap">
      <span className={signClass(value)} aria-label={`${label} ${word}`}>
        {signedUsd(value)}
      </span>
      <span className="sr-only">{` ${word}`}</span>
    </span>
  );
}

export function StatusBadge({ status }: { status: string }) {
  return <span className={`badge badge-${status}`}>{status.replace(/_/g, " ")}</span>;
}

export function Field({
  label,
  value,
  mono = true,
}: {
  label: string;
  value: React.ReactNode;
  mono?: boolean;
}) {
  return (
    <div className="field">
      <dt>{label}</dt>
      <dd className={mono ? "num" : undefined}>{value}</dd>
    </div>
  );
}

export function Stock({
  qty: size,
  px,
}: {
  qty: string | number | null | undefined;
  px: string | number | null | undefined;
}) {
  return (
    <span className="num">
      {qty(size)} @ {price(px)}
    </span>
  );
}

export function Timestamp({ iso, relative = false }: { iso: string | null; relative?: boolean }) {
  return (
    <time className="num" dateTime={iso ?? undefined} title={utc(iso)}>
      {relative ? ago(iso) : utc(iso)}
    </time>
  );
}

export function Stale({ seconds }: { seconds: number | null }) {
  if (seconds === null) return <span className="badge badge-empty">no data yet</span>;
  if (seconds > 120) {
    return (
      <span className="badge badge-stale" role="status">
        STALE · {ago(new Date(Date.now() - seconds * 1000).toISOString())}
      </span>
    );
  }
  return (
    <span className="badge badge-ok" role="status">
      fresh · {seconds}s
    </span>
  );
}

export function Empty({ children }: { children: React.ReactNode }) {
  return <p className="empty">{children}</p>;
}

export function ErrorNote({ children }: { children: React.ReactNode }) {
  return (
    <p className="error-note" role="alert">
      {children}
    </p>
  );
}
