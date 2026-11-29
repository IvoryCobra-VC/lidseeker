import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import type { ImportAlbum, ImportConfirmOut, ImportJob, ImportSources } from "../types";
import { MediaRow } from "../components/MediaRow";
import { EmptyState } from "../components/States";

const POLL_MS = 1000;

const SOURCE_LABEL: Record<string, string> = {
  spotify: "Spotify",
  listenbrainz: "ListenBrainz",
  csv: "CSV",
  text: "Pasted list",
};

/** An album can't be ticked when it's already owned or already requested. */
const locked = (a: ImportAlbum) => a.inLibrary || a.requested;

export function Import() {
  const [sources, setSources] = useState<ImportSources | null>(null);
  const [text, setText] = useState("");
  const [job, setJob] = useState<ImportJob | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [submitting, setSubmitting] = useState(false);
  const [done, setDone] = useState<ImportConfirmOut | null>(null);
  const timer = useRef<number | null>(null);

  useEffect(() => {
    api.importSources().then(setSources).catch(() => setSources(null));
    return () => {
      if (timer.current) window.clearTimeout(timer.current);
    };
  }, []);

  const poll = (jobId: string) => {
    timer.current = window.setTimeout(async () => {
      try {
        const j = await api.importJob(jobId);
        setJob(j);
        if (j.state === "running") poll(jobId);
        else if (j.state === "done" && j.result) {
          setPicked(new Set(j.result.albums.filter((a) => !locked(a)).map((a) => a.foreignId)));
        }
      } catch (e: unknown) {
        setError(e instanceof Error ? e.message : "Import failed");
        setJob(null);
      }
    }, POLL_MS);
  };

  const start = async () => {
    if (!text.trim()) return;
    setError(null);
    setDone(null);
    setJob(null);
    try {
      const j = await api.importPreview(text.trim());
      setJob(j);
      poll(j.jobId);
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : "Import failed");
    }
  };

  const onFile = async (f: File | undefined) => {
    if (!f) return;
    setText(await f.text());
  };

  const reset = () => {
    if (timer.current) window.clearTimeout(timer.current);
    setJob(null);
    setDone(null);
    setError(null);
    setPicked(new Set());
  };

  const toggle = (fid: string) =>
    setPicked((s) => {
      const n = new Set(s);
      if (n.has(fid)) n.delete(fid);
      else n.add(fid);
      return n;
    });

  const confirm = async () => {
    if (!job) return;
    setSubmitting(true);
    setError(null);
    try {
      setDone(await api.importConfirm(job.jobId, [...picked]));
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : "Request failed");
    } finally {
      setSubmitting(false);
    }
  };

  const running = job?.state === "running";
  const result = job?.state === "done" ? job.result : null;
  const pct = job && job.progress.total ? (100 * job.progress.done) / job.progress.total : 0;

  const placeholder = [
    sources?.spotify ? "Paste a Spotify or ListenBrainz playlist link," : "Paste a ListenBrainz playlist link,",
    "or one song per line:",
    "",
    "Radiohead - Airbag",
    "Daft Punk – Discovery",
  ].join("\n");

  if (done) {
    return (
      <EmptyState
        icon="✅"
        title={done.queued ? `Requested ${done.queued} album${done.queued === 1 ? "" : "s"}` : "Nothing new to request"}
        message={done.skipped ? `${done.skipped} skipped (already in your library or requested).` : undefined}
        action={
          <div className="btnrow" style={{ justifyContent: "center" }}>
            <Link className="btn primary" to="/requests">
              View requests
            </Link>
            <button className="btn ghost" onClick={reset}>
              Import another
            </button>
          </div>
        }
      />
    );
  }

  return (
    <>
      <h2 className="section-title" style={{ marginBottom: 10 }}>
        Import a playlist
      </h2>

      {!result && (
        <div className="card panel">
          <textarea
            className="import-text"
            placeholder={placeholder}
            value={text}
            disabled={running}
            onChange={(e) => setText(e.target.value)}
          />
          <div className="import-actions">
            <button className="btn primary" onClick={start} disabled={running || !text.trim()}>
              {running ? "Matching…" : "Find albums"}
            </button>
            <label className="btn ghost" style={{ cursor: running ? "default" : "pointer" }}>
              Load CSV…
              <input
                type="file"
                accept=".csv,.tsv,.txt,text/csv,text/plain"
                hidden
                disabled={running}
                onChange={(e) => onFile(e.target.files?.[0])}
              />
            </label>
          </div>
          <p className="muted" style={{ fontSize: 13, margin: 0 }}>
            {sources?.spotify === false && "Spotify links aren't set up on this server. "}
            CSV needs an artist column plus a track or album column (Exportify exports work as-is). Up to{" "}
            {sources?.maxTracks ?? 500} tracks.
          </p>
          {running && job && (
            <div style={{ marginTop: 12 }}>
              <div className="bar">
                <div style={{ width: `${pct}%` }} />
              </div>
              <div className="muted" style={{ fontSize: 13 }}>
                {job.progress.total
                  ? `Matching tracks… ${job.progress.done}/${job.progress.total}`
                  : "Reading playlist…"}
              </div>
            </div>
          )}
        </div>
      )}

      {(error || job?.state === "error") && (
        <div className="card panel" style={{ color: "var(--danger)" }}>
          {error || job?.error}
        </div>
      )}

      {result && (
        <>
          <div className="card panel">
            <div style={{ fontWeight: 600 }}>{result.title}</div>
            <div className="muted" style={{ fontSize: 13 }}>
              {SOURCE_LABEL[result.source] ?? result.source} · {result.totalTracks} track
              {result.totalTracks === 1 ? "" : "s"} → {result.albums.length} album
              {result.albums.length === 1 ? "" : "s"}
            </div>
            {result.notice && <div className="toast">{result.notice}</div>}
            <div className="import-actions">
              <button className="btn primary" onClick={confirm} disabled={submitting || picked.size === 0}>
                {submitting ? "Requesting…" : `Request (${picked.size})`}
              </button>
              <button className="btn ghost" onClick={reset}>
                Start over
              </button>
            </div>
          </div>

          {result.albums.length === 0 ? (
            <EmptyState icon="🤷" title="No albums matched" message="Check the unmatched lines below." />
          ) : (
            <div className="card stack" style={{ padding: 0 }}>
              {result.albums.map((a) => {
                const off = locked(a);
                return (
                  <div key={a.foreignId} className={off ? "disabled" : ""}>
                    <MediaRow
                      imageUrl={a.imageUrl}
                      title={a.title}
                      subtitle={[
                        a.artist,
                        a.year,
                        `${a.tracksMatched} track${a.tracksMatched === 1 ? "" : "s"} from this playlist`,
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                      onClick={off ? undefined : () => toggle(a.foreignId)}
                      trailing={
                        a.inLibrary ? (
                          <span className="statuschip available">In library</span>
                        ) : a.requested ? (
                          <span className="statuschip">Requested</span>
                        ) : (
                          <input
                            type="checkbox"
                            className="import-check"
                            aria-label={`Request ${a.title}`}
                            checked={picked.has(a.foreignId)}
                            onChange={() => toggle(a.foreignId)}
                          />
                        )
                      }
                    />
                  </div>
                );
              })}
            </div>
          )}

          {result.unmatched.length > 0 && (
            <div className="card panel" style={{ marginTop: 12 }}>
              <div style={{ fontWeight: 600 }}>Couldn't match {result.unmatched.length}</div>
              <ul className="unmatched">
                {result.unmatched.slice(0, 200).map((line, i) => (
                  <li key={i}>{line}</li>
                ))}
              </ul>
            </div>
          )}
        </>
      )}
    </>
  );
}
