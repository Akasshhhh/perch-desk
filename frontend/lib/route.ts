import { NextResponse, type NextRequest } from "next/server";
import { API_BASE } from "@/lib/backend";
import { SESSION_COOKIE, isSession, operatorPassword } from "@/lib/session";

/** Server-side write proxy: verifies the session cookie, then adds the operator
 * header the backend requires. The password never reaches client JS. */
export async function writeProxy(request: NextRequest, path: string) {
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
      signal: AbortSignal.timeout(30000),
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
