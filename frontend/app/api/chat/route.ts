import { NextResponse, type NextRequest } from "next/server";
import { API_BASE } from "@/lib/backend";
import { SESSION_COOKIE, isSession } from "@/lib/session";

// SSE relay for the chat copilot. The browser never talks to FastAPI: this handler
// checks the session cookie, forwards the message, and pipes the event stream back.
// Chat is read-only; the only write path is /api/actions/chat/confirm.
export async function POST(request: NextRequest) {
  if (!isSession(request.cookies.get(SESSION_COOKIE)?.value)) {
    return NextResponse.json({ error: "not signed in" }, { status: 401 });
  }
  const body = await request.text();
  try {
    const upstream = await fetch(`${API_BASE}/api/chat`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: body || "{}",
      cache: "no-store",
    });
    return new NextResponse(upstream.body, {
      status: upstream.status,
      headers: {
        "content-type": upstream.headers.get("content-type") ?? "text/event-stream",
        "cache-control": "no-store",
        "x-accel-buffering": "no",
      },
    });
  } catch {
    return NextResponse.json({ error: "backend unreachable" }, { status: 502 });
  }
}
