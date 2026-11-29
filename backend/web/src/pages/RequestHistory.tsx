import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import type { MusicRequest, RequestEvent } from "../types";
import { MediaRow } from "../components/MediaRow";
import { StatusChip } from "../components/StatusChip";
import { Timeline, formatWhen } from "../components/Timeline";
import { EmptyState, Spinner } from "../components/States";
import { batchLabel } from "./requestGroups";

const FILTERS: { key: string | null; label: string }[] = [
  { key: null, label: "All" },
  { key: "available", label: "Available" },
  { key: "failed", label: "Failed" },
  { key: "pending", label: "Pending" },
];

/** Every request ever, including ones cleared off the list. */
export function RequestHistory() {
  const [items, setItems] = useState<MusicRequest[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [status, setStatus] = useState<string | null>(null);
  const [term, setTerm] = useState("");
  const [q, setQ] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<number | null>(null);
  const [events, setEvents] = useState<Record<number, RequestEvent[] | null>>({});

  const load = useCallback(
    async (p: number) => {
      setLoading(true);
      try {
        const res = await api.history({ status, q, page: p });
        setItems((prev) => (p === 1 ? res.items : [...prev, ...res.items]));
        setTotal(res.total);
        setPage(p);
        setError(null);
      } catch (e: unknown) {
        setError(e instanceof Error && e.message ? e.message : "Couldn't load history");
      } finally {
        setLoading(false);
      }
    },
    [status, q],
  );

  useEffect(() => {
    load(1);
  }, [load]);

  const toggle = (id: number) => {
    const open = expanded === id ? null : id;
    setExpanded(open);
    if (open !== null && events[open] === undefined) {
      setEvents((e) => ({ ...e, [open]: null }));
      api
        .requestEvents(open)
        .then((ev) => setEvents((e) => ({ ...e, [open]: ev })))
        .catch(() => setEvents((e) => ({ ...e, [open]: [] })));
    }
  };

  return (
    <>
      <div className="searchbar">
        <input
          placeholder="Search history…"
          value={term}
          onChange={(e) => setTerm(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && setQ(term.trim())}
        />
        <button className="btn primary" onClick={() => setQ(term.trim())}>
          Search
        </button>
      </div>
      <div className="chips" style={{ marginBottom: 12 }}>
        {FILTERS.map((f) => (
          <button
            key={f.label}
            className={"chip" + (status === f.key ? " on" : "")}
            onClick={() => setStatus(f.key)}
          >
            {f.label}
          </button>
        ))}
      </div>

      {loading && items.length === 0 ? (
        <Spinner />
      ) : error && items.length === 0 ? (
        <EmptyState icon="☁️" title="Couldn't load history" message={error} />
      ) : items.length === 0 ? (
        <EmptyState icon="🗂️" title="Nothing here" message="Requests you make show up here, even after you clear them." />
      ) : (
        <>
          <div className="muted" style={{ fontSize: 13, marginBottom: 8 }}>
            {total} request{total === 1 ? "" : "s"}
          </div>
          <div className="stack">
            {items.map((req) => {
              const subtitle = [
                req.artist,
                formatWhen(req.createdAt),
                req.batchId ? batchLabel(req.batchKind, req.batchTitle) : null,
                req.hidden ? "cleared" : null,
                req.requestedBy ? `by ${req.requestedBy}` : null,
              ]
                .filter(Boolean)
                .join(" · ");
              const isOpen = expanded === req.id;
              return (
                <div className="card" key={req.id}>
                  <MediaRow
                    imageUrl={req.imageUrl}
                    title={req.title || req.foreignId}
                    subtitle={subtitle}
                    onClick={() => toggle(req.id)}
                    trailing={<StatusChip status={req.status} />}
                  />
                  {isOpen && (
                    <div className="pipeline">
                      {req.failureReason && <div className="detail fail">{req.failureReason}</div>}
                      <Timeline events={events[req.id]} />
                    </div>
                  )}
                </div>
              );
            })}
          </div>
          {items.length < total && (
            <div style={{ textAlign: "center", marginTop: 14 }}>
              <button className="btn" onClick={() => load(page + 1)} disabled={loading}>
                {loading ? "Loading…" : "Load more"}
              </button>
            </div>
          )}
        </>
      )}
    </>
  );
}
