import { NextResponse, type NextRequest } from "next/server";
import { API_BASE } from "@/lib/backend";
import { isSameOrigin } from "@/lib/route";
import { SESSION_COOKIE, SESSION_MAX_AGE, sessionToken } from "@/lib/session";
import { throttled } from "@/lib/throttle";

/** Behind a proxy the client IP is the first hop in x-forwarded-for. */
function clientKey(request: NextRequest): string {
  const fwd = request.headers.get("x-forwarded-for");
  if (fwd) {
    const first = fwd.split(",")[0]?.trim();
    if (first) return first;
  }
  return request.headers.get("x-real-ip") ?? "unknown";
}

// Login: verify the password against the backend's operator route, then set an
// httpOnly cookie holding an HMAC of it (never the password). Client JS cannot
// read the cookie, and no NEXT_PUBLIC var ever holds a secret.
export async function POST(request: NextRequest) {
  if (!isSameOrigin(request)) {
    return NextResponse.json({ error: "cross-origin login refused" }, { status: 403 });
  }
  if (throttled(clientKey(request))) {
    return NextResponse.json(
      { error: "too many login attempts — wait a minute" },
      { status: 429, headers: { "retry-after": "60" } },
    );
  }
  const body = await request.json().catch(() => ({}));
  const password = typeof body?.password === "string" ? body.password : "";
  const token = sessionToken();
  if (!token) {
    return NextResponse.json(
      { error: "OPERATOR_PASSWORD and APP_SECRET must both be set on the web server" },
      { status: 503 },
    );
  }
  let res: Response;
  try {
    res = await fetch(`${API_BASE}/api/operator/verify`, {
      headers: { "x-operator-password": password },
      cache: "no-store",
      signal: AbortSignal.timeout(5000),
    });
  } catch {
    return NextResponse.json({ error: "backend unreachable" }, { status: 502 });
  }
  if (res.status === 503) {
    return NextResponse.json(
      { error: "operator surface is disabled on the backend (OPERATOR_PASSWORD unset)" },
      { status: 503 },
    );
  }
  if (res.status === 401) {
    return NextResponse.json({ error: "wrong operator password" }, { status: 401 });
  }
  if (!res.ok) {
    return NextResponse.json({ error: `backend HTTP ${res.status}` }, { status: 502 });
  }
  const out = NextResponse.json({ ok: true });
  out.cookies.set(SESSION_COOKIE, token, {
    httpOnly: true,
    sameSite: "strict",
    secure: process.env.COOKIE_SECURE === "true",
    path: "/",
    maxAge: SESSION_MAX_AGE,
  });
  return out;
}

export async function DELETE() {
  const out = NextResponse.json({ ok: true });
  out.cookies.delete(SESSION_COOKIE);
  return out;
}
