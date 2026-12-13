import Link from "next/link";
import type { Metadata } from "next";
import "./globals.css";
import { apiGet } from "@/lib/backend";
import type { AppState } from "@/lib/contracts";
import { SystemBar } from "@/components/SystemBar";
import { KillSwitch } from "@/components/KillSwitch";
import { LogoutButton } from "@/components/LogoutButton";
import { ChatPanel } from "@/components/ChatPanel";

export const metadata: Metadata = {
  title: "Perp Desk",
  description: "Multi-agent perp DEX desk: runs, approvals, positions, audit",
};

// Live state on every request — this desk must never serve a cached kill switch.
export const dynamic = "force-dynamic";

export default async function RootLayout({ children }: { children: React.ReactNode }) {
  // 1.5 s, not the 5 s default: a dead API must not stall the shell that carries
  // the network banner and kill switch. Pages have their own loading boundary.
  const res = await apiGet<AppState>("/api/state", 1500);
  const state = res.ok ? res.data : null;
  const now = new Date().toISOString();
  return (
    <html lang="en">
      <body>
        <SystemBar
          state={state}
          error={res.ok ? undefined : res.error}
          fetchedAt={now}
        />
        <KillSwitch
          initial={state?.kill_switch ?? null}
          network={state?.network ?? null}
          initialCheckedAt={state?.checked_at ?? now}
        />
        <nav className="nav" aria-label="Main">
          <Link href="/runs">Runs</Link>
          <Link href="/desk">Desk</Link>
          <Link href="/history">History</Link>
          <span className="spacer" />
          <LogoutButton />
        </nav>
        <main>{children}</main>
        <ChatPanel />
        <footer className="footer muted">
          Paper by default · every order passes the deterministic gate · times in UTC
        </footer>
      </body>
    </html>
  );
}
