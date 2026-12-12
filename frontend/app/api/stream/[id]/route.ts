import { NextResponse, type NextRequest } from "next/server";
import { API_BASE } from "@/lib/backend";
import { requireSession } from "@/lib/route";

export const dynamic = "force-dynamic";

// SSE proxy: the browser's EventSource cannot send the cookie-less backend a
// header, so the stream is relayed server-side and the body is piped verbatim.
export async function GET(
  request: NextRequest,
  context: { params: Promise<{ id: string }> },
) {
  if (!requireSession(request)) {
    return NextResponse.json({ error: "not signed in" }, { status: 401 });
  }
  const { id } = await context.params;
  try {
    const res = await fetch(`${API_BASE}/api/runs/${encodeURIComponent(id)}/stream`, {
      cache: "no-store",
      signal: request.signal,
    });
    if (!res.ok || !res.body) {
      return NextResponse.json({ error: `stream HTTP ${res.status}` }, { status: 502 });
    }
    return new Response(res.body, {
      headers: {
        "content-type": "text/event-stream; charset=utf-8",
        "cache-control": "no-cache, no-transform",
        connection: "keep-alive",
        "x-accel-buffering": "no",
      },
    });
  } catch (e) {
    return NextResponse.json(
      { error: `backend unreachable: ${e instanceof Error ? e.name : "error"}` },
      { status: 502 },
    );
  }
}
