import Link from "next/link";
import { notFound } from "next/navigation";
import { apiGet } from "@/lib/backend";
import type { RunDetail } from "@/lib/contracts";
import { ErrorNote } from "@/components/bits";
import { RunStream } from "@/components/RunStream";

export const dynamic = "force-dynamic";

export default async function RunPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const res = await apiGet<RunDetail>(`/api/runs/${encodeURIComponent(id)}`);
  if (!res.ok) {
    if (res.status === 404) notFound();
    return (
      <div>
        <h1>Run {id.slice(0, 8)}</h1>
        <ErrorNote>
          Could not load this run: {res.error}. The stream is unavailable until the API
          recovers — tried <code>/api/runs/{id}</code>.
        </ErrorNote>
        <p>
          <Link href="/runs">← back to runs</Link>
        </p>
      </div>
    );
  }
  return <RunStream runId={id} initial={res.data} />;
}
