import { NextResponse, type NextRequest } from "next/server";
import { API_BASE } from "@/lib/backend";
import { SESSION_COOKIE, isSession, operatorPassword } from "@/lib/session";

/** Server-side write proxy: verifies the session cookie, then adds the operator
 * header the backend requires. The password never reaches client JS. */
export async function writeProxy(request: NextRequest, path: string) {
  if (!isSameOrigin(request)) {
    return NextResponse.json({ error: "cross-origin write refused" }, { status: 403 });
  }
  if (!isSession(request.cookies.get(SESSION_COOKIE)?.value)) {
    return NextResponse.json({ error: "not signed in" }, { status: 401 });
  }
  const password = operatorPassword();
  if (!password) {
    return NextResponse.json(
      { error: "OPERATOR_PASSWORD is not configured on the web server" },
      { status: 503 },
    );
  }
  const body = await request.text();
  try {
    const res = await fetch(`${API_BASE}${path}`, {
      method: "POST",
      headers: { "content-type": "application/json", "x-operator-password": password },
      body: body || "{}",
      cache: "no-store",
      // Approve may run the executor inline (live venue submit + stop placement).
      signal: AbortSignal.timeout(120000),
    });
    const text = await res.text();
    return new NextResponse(text, {
      status: res.status,
      headers: { "content-type": res.headers.get("content-type") ?? "application/json" },
    });
  } catch (e) {
    return NextResponse.json(
      { error: `backend unreachable: ${e instanceof Error ? e.name : "error"}` },
      { status: 502 },
    );
  }
}

export function requireSession(request: NextRequest) {
  return isSession(request.cookies.get(SESSION_COOKIE)?.value);
}

/** CSRF defence in depth behind the SameSite=strict cookie: a browser POST must
 * carry an Origin (or Referer) whose host is ours. A request with neither header
 * is a non-browser client (curl, a health probe) that holds no cookie, so it is
 * allowed — it cannot be tricked into carrying one. */
export function isSameOrigin(request: { headers: Headers }): boolean {
  const raw = request.headers.get("origin") ?? request.headers.get("referer");
  if (!raw) return true;
  const expected =
    request.headers.get("x-forwarded-host") ?? request.headers.get("host");
  try {
    const origin = new URL(raw);
    if (origin.protocol !== "http:" && origin.protocol !== "https:") return false;
    return Boolean(expected) && origin.host === expected;
  } catch {
    return false; // includes the literal "null" origin
  }
}
