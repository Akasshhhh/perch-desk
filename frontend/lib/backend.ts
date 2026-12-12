// Server-side only: the browser never talks to FastAPI (no CORS change needed and
// no backend credential ever reaches client JS).
// Server-only by import graph (route handlers + server components); the browser
// never imports this module.

export const API_BASE =
  process.env.API_BASE_URL ?? process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

export type ApiResult<T> = { ok: true; data: T } | { ok: false; error: string; status?: number };

export async function apiGet<T>(path: string, timeoutMs = 5000): Promise<ApiResult<T>> {
  try {
    const res = await fetch(`${API_BASE}${path}`, {
      cache: "no-store",
      signal: AbortSignal.timeout(timeoutMs),
    });
    if (!res.ok) {
      return { ok: false, error: `${path} → HTTP ${res.status}`, status: res.status };
    }
    return { ok: true, data: (await res.json()) as T };
  } catch (e) {
    return {
      ok: false,
      error: `backend unreachable at ${API_BASE} (${e instanceof Error ? e.name : "error"})`,
    };
  }
}
