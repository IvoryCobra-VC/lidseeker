import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../api";
import type { SearchResult } from "../types";
import { MediaRow } from "../components/MediaRow";
import { RequestButton, type ReqState } from "../components/RequestButton";
import { EmptyState, Spinner } from "../components/States";
import { EditionPicker } from "../components/EditionPicker";

type Tab = "album" | "artist" | "track";
const TAB_LABEL: Record<Tab, string> = { album: "Albums", artist: "Artists", track: "Songs" };

export function Search() {
  const nav = useNavigate();
  const [tab, setTab] = useState<Tab>("album");
  const [term, setTerm] = useState("");
  const [results, setResults] = useState<SearchResult[]>([]);
  const [loading, setLoading] = useState(false);
  const [searched, setSearched] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [reqState, setReqState] = useState<Record<string, ReqState>>({});
  // Track requests: show a confirmation dialog before requesting the parent album.
  const [confirmTrack, setConfirmTrack] = useState<SearchResult | null>(null);
  // Album (or a song's album) whose edition is being chosen before requesting.
  const [picking, setPicking] = useState<SearchResult | null>(null);

  const run = async (t: Tab = tab) => {
    if (!term.trim()) return;
    setLoading(true);
    setError(null);
    try {
      const res = await api.search(term.trim(), t);
      setResults(res);
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : "Search failed");
      setResults([]);
    } finally {
      setLoading(false);
      setSearched(true);
    }
  };

  const switchTab = (t: Tab) => {
    setTab(t);
    setResults([]);
    setSearched(false);
    if (term.trim()) run(t);
  };

  const doRequest = async (r: SearchResult, releaseForeignId?: string) => {
    setReqState((s) => ({ ...s, [r.foreignId]: "loading" }));
    try {
      const body =
        r.type === "track"
          ? { type: "track" as const, foreignId: r.foreignId, albumForeignId: r.albumForeignId ?? undefined, releaseForeignId }
          : { type: "album" as const, foreignId: r.foreignId, releaseForeignId };
      const res = await api.request(body);
      setReqState((s) => ({ ...s, [r.foreignId]: res.status === "error" ? "error" : "done" }));
    } catch {
      setReqState((s) => ({ ...s, [r.foreignId]: "error" }));
    }
  };

  // Pick the edition first (skipped automatically when there's only one).
  const pickEdition = (r: SearchResult) => {
    if (r.type === "track" && !r.albumForeignId) return doRequest(r);
    setReqState((s) => ({ ...s, [r.foreignId]: "loading" }));
    setPicking(r);
  };

  const request = (r: SearchResult) => {
    if (r.type === "track") {
      // Track requests add the full album — warn the user first.
      setConfirmTrack(r);
    } else {
      pickEdition(r);
    }
  };

  return (
    <>
      <div className="searchbar">
        <input
          placeholder={`Search ${TAB_LABEL[tab].toLowerCase()}…`}
          value={term}
          onChange={(e) => setTerm(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && run()}
        />
        <button className="btn primary" onClick={() => run()}>
          Search
        </button>
      </div>

      <div className="tabs" style={{ marginBottom: 14 }}>
        {(["album", "artist", "track"] as Tab[]).map((t) => (
          <button key={t} className={tab === t ? "on" : ""} onClick={() => switchTab(t)}>
            {TAB_LABEL[t]}
          </button>
        ))}
      </div>

      {loading ? (
        <Spinner />
      ) : error ? (
        <EmptyState icon="☁️" title="Search failed" message={error} />
      ) : !searched ? (
        <EmptyState
          icon="🔎"
          title="Search for music"
          message={`Find ${TAB_LABEL[tab].toLowerCase()} to request.`}
          action={
            <button className="btn ghost" onClick={() => nav("/import")}>
              Import a playlist…
            </button>
          }
        />
      ) : results.length === 0 ? (
        <EmptyState icon="🤷" title="No results" message="Try a different search." />
      ) : (
        <div className="card stack" style={{ padding: 0 }}>
          {results.map((r) =>
            r.type === "artist" ? (
              <MediaRow
                key={r.foreignId}
                imageUrl={r.imageUrl}
                title={r.title}
                subtitle="Artist"
                onClick={() => nav(`/artist/${encodeURIComponent(r.foreignId)}?name=${encodeURIComponent(r.title)}`)}
                trailing={<span className="muted">›</span>}
              />
            ) : (
              <MediaRow
                key={r.foreignId}
                imageUrl={r.imageUrl}
                title={r.title}
                subtitle={[
                  r.inLibrary ? null : null,
                  r.artist,
                  r.albumTitle,
                  r.year,
                ].filter(Boolean).join(" · ")}
                onClick={
                  r.type === "album" && r.artistForeignId
                    ? () => nav(`/artist/${encodeURIComponent(r.artistForeignId!)}?name=${encodeURIComponent(r.artist ?? "")}`)
                    : undefined
                }
                trailing={
                  r.inLibrary ? (
                    <span className="statuschip available">In library</span>
                  ) : (
                    <RequestButton
                      inLibrary={false}
                      requested={r.requested}
                      state={reqState[r.foreignId] ?? "idle"}
                      onClick={() => request(r)}
                    />
                  )
                }
              />
            ),
          )}
        </div>
      )}

      {/* Track → album confirmation dialog */}
      {confirmTrack && (
        <div className="backdrop" onClick={() => setConfirmTrack(null)}>
          <div className="dialog" onClick={(e) => e.stopPropagation()}>
            <h3>Request full album?</h3>
            <p className="muted">
              Requesting "<b>{confirmTrack.title}</b>" will download the full album
              {confirmTrack.albumTitle ? <> <b>"{confirmTrack.albumTitle}"</b></> : ""}.
              Individual track downloads aren't supported yet.
            </p>
            <div className="actions">
              <button className="btn ghost" onClick={() => setConfirmTrack(null)}>
                Cancel
              </button>
              <button
                className="btn primary"
                onClick={() => {
                  pickEdition(confirmTrack);
                  setConfirmTrack(null);
                }}
              >
                Request album
              </button>
            </div>
          </div>
        </div>
      )}

      {picking && (
        <EditionPicker
          foreignId={picking.type === "track" ? picking.albumForeignId! : picking.foreignId}
          title={[picking.type === "track" ? picking.albumTitle : picking.title, picking.artist]
            .filter(Boolean)
            .join(" · ")}
          onPick={(rel) => {
            const r = picking;
            setPicking(null);
            doRequest(r, rel);
          }}
          onCancel={() => {
            setReqState((s) => ({ ...s, [picking.foreignId]: "idle" }));
            setPicking(null);
          }}
        />
      )}
    </>
  );
}
