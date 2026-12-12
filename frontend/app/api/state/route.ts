import { NextResponse, type NextRequest } from "next/server";
import { apiGet } from "@/lib/backend";
import type { AppState } from "@/lib/contracts";
import { requireSession } from "@/lib/route";

// Browser poll target for the persistent bar (the kill switch refreshes from it).
export async function GET(request: NextRequest) {
  if (!requireSession(request)) {
    return NextResponse.json({ error: "not signed in" }, { status: 401 });
  }
  const res = await apiGet<AppState>("/api/state");
  return res.ok
    ? NextResponse.json(res.data)
    : NextResponse.json({ error: res.error }, { status: 502 });
}
