import type { RequestEvent } from "../types";

const LABELS: Record<string, string> = {
  pending: "Requested",
  downloading: "Downloading",
  available: "Available",
  failed: "Gave up",
  error: "Error",
};

/** "14:02" today, "3 Nov 14:02" this year, else "3 Nov 2025". */
export function formatWhen(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const now = new Date();
  const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (d.toDateString() === now.toDateString()) return time;
  const day = d.toLocaleDateString([], { day: "numeric", month: "short" });
  if (d.getFullYear() === now.getFullYear()) return `${day} ${time}`;
  return d.toLocaleDateString([], { day: "numeric", month: "short", year: "numeric" });
}

/** A request's status history: "Requested 14:02 → Downloading 14:09 → Available 14:31". */
export function Timeline({ events }: { events: RequestEvent[] | null | undefined }) {
  if (!events) return <div className="timeline muted">Loading history…</div>;
  if (events.length === 0) return null;
  return (
    <ol className="timeline" aria-label="Request history">
      {events.map((e, i) => (
        <li key={i} className={`ev ${e.status}`} title={e.detail ?? undefined}>
          <span className="what">{LABELS[e.status] ?? e.status}</span>{" "}
          <span className="muted">{formatWhen(e.at)}</span>
          {e.detail && (e.status === "failed" || e.status === "error") && (
            <span className="why"> · {e.detail}</span>
          )}
        </li>
      ))}
    </ol>
  );
}
