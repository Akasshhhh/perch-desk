import { NextResponse, type NextRequest } from "next/server";
import { writeProxy } from "@/lib/route";

// One allow-listed write entry point. Anything not in this map cannot reach the
// backend from the browser, and every target needs the operator header.
const ALLOW: Record<string, string> = {
  "kill-switch": "/api/kill-switch",
  runs: "/api/runs",
  network: "/api/network",
  "mainnet/unlock": "/api/mainnet/unlock",
  "mainnet/lock": "/api/mainnet/lock",
  "chat/confirm": "/api/chat/confirm",
};

export async function POST(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> },
) {
  const { path } = await context.params;
  const key = path.join("/");
  if (path[0] === "approvals" && path.length === 2) {
    return writeProxy(request, `/api/approvals/${encodeURIComponent(path[1])}/decide`);
  }
  const target = ALLOW[key];
  if (!target) {
    return NextResponse.json({ error: `unknown action ${key}` }, { status: 404 });
  }
  return writeProxy(request, target);
}
