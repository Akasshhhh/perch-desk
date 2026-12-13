// Per-IP login throttle. One process, one bounded map: at most MAX_KEYS callers
// tracked, oldest insertion evicted once full.
//
// ponytail: in-memory and per process, so N web replicas give N×10 attempts/min —
// move to Redis if the web tier ever scales past one replica.
const WINDOW_MS = 60_000;
const MAX_HITS = 10;
const MAX_KEYS = 1000;

const hits = new Map<string, number[]>();

export function throttled(key: string, now = Date.now()): boolean {
  const recent = (hits.get(key) ?? []).filter((t) => now - t < WINDOW_MS);
  if (recent.length >= MAX_HITS) {
    hits.set(key, recent);
    return true;
  }
  recent.push(now);
  hits.set(key, recent);
  if (hits.size > MAX_KEYS) {
    const oldest = hits.keys().next().value;
    if (oldest !== undefined && oldest !== key) hits.delete(oldest);
  }
  return false;
}

/** Test seam only. */
export function resetThrottle(): void {
  hits.clear();
}
