import type { MusicRequest } from "../types";

export type RequestEntry =
  | { kind: "single"; req: MusicRequest }
  | {
      kind: "batch";
      batchId: number;
      label: string; // "Artist: Some Artist"
      ready: number;
      total: number;
      items: MusicRequest[];
    };

const KIND_LABELS: Record<string, string> = { artist: "Artist", playlist: "Playlist" };

/** "Artist: X" / "Playlist: Y" for a batch header. */
export function batchLabel(kind: string | null | undefined, title: string | null | undefined) {
  const k = KIND_LABELS[kind ?? ""] ?? "Batch";
  return `${k}: ${title || "Untitled"}`;
}

/**
 * Collapse rows that share a batchId into one entry, placed where its newest
 * row was (the list is newest-first), so a whole-artist or playlist request
 * reads as one header instead of 30 rows. Ready/total come from the server
 * (they include cleared rows); fall back to counting the visible rows.
 */
export function groupRequests(items: MusicRequest[]): RequestEntry[] {
  const out: RequestEntry[] = [];
  const byBatch = new Map<number, Extract<RequestEntry, { kind: "batch" }>>();
  for (const req of items) {
    const id = req.batchId;
    if (id == null) {
      out.push({ kind: "single", req });
      continue;
    }
    let g = byBatch.get(id);
    if (!g) {
      g = {
        kind: "batch",
        batchId: id,
        label: batchLabel(req.batchKind, req.batchTitle),
        ready: 0,
        total: 0,
        items: [],
      };
      byBatch.set(id, g);
      out.push(g);
    }
    g.items.push(req);
  }
  for (const g of byBatch.values()) {
    const first = g.items[0];
    g.total = first.batchTotal ?? g.items.length;
    g.ready = first.batchReady ?? g.items.filter((r) => r.status === "available").length;
  }
  return out;
}
