import { useEffect, useState } from "react";
import { api } from "../api";
import type { ArtistScope, RequestAllOut, RequestAllPreview } from "../types";

// A batch bigger than this needs a second, explicit confirmation.
export const LARGE_BATCH = 25;

const SCOPES: { key: ArtistScope; label: string; hint: string }[] = [
  { key: "studio", label: "Studio albums", hint: "No live, compilations or remixes" },
  { key: "albums_eps", label: "Albums + EPs", hint: "Studio albums and EPs" },
  { key: "everything", label: "Everything", hint: "Every release listed, singles included" },
];

const plural = (n: number, one: string) => `${n} ${one}${n === 1 ? "" : "s"}`;

/** "Request all…" for an artist: pick a scope, optionally also get future
 *  releases (off by default, asked each time), see what it would add. */
export function RequestAllDialog({
  artistId,
  artistName,
  onClose,
  onDone,
}: {
  artistId: string;
  artistName: string;
  onClose: () => void;
  onDone: (out: RequestAllOut) => void;
}) {
  const [scope, setScope] = useState<ArtistScope>("studio");
  const [includeFuture, setIncludeFuture] = useState(false);
  const [preview, setPreview] = useState<RequestAllPreview | null>(null);
  const [counts, setCounts] = useState<RequestAllPreview["scopes"]>({});
  const [error, setError] = useState<string | null>(null);
  const [confirmLarge, setConfirmLarge] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    let alive = true;
    setPreview(null);
    setConfirmLarge(false);
    api
      .requestAllPreview(artistId, scope)
      .then((p) => {
        if (!alive) return;
        setPreview(p);
        setCounts(p.scopes ?? {});
        setError(null);
      })
      .catch((e) => alive && setError(e.message || "Couldn't load the discography"));
    return () => {
      alive = false;
    };
  }, [artistId, scope]);

  const toRequest = preview?.toRequest ?? 0;

  const submit = async () => {
    if (!preview || toRequest === 0 || submitting) return;
    if (toRequest > LARGE_BATCH && !confirmLarge) {
      setConfirmLarge(true);
      return;
    }
    setSubmitting(true);
    try {
      onDone(await api.requestAll(artistId, scope, includeFuture));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Request failed");
      setSubmitting(false);
    }
  };

  const skipped = preview ? preview.alreadyInLibrary + preview.alreadyRequested : 0;

  return (
    <div className="backdrop" onClick={onClose}>
      <div className="dialog" role="dialog" aria-label={`Request all by ${artistName}`}
        onClick={(e) => e.stopPropagation()}>
        <h3>Request all by {artistName}</h3>

        <div className="stack" style={{ gap: 6 }} role="radiogroup">
          {SCOPES.map((s) => (
            <label key={s.key} style={{ display: "flex", gap: 10, alignItems: "flex-start", cursor: "pointer" }}>
              <input
                type="radio"
                name="scope"
                checked={scope === s.key}
                onChange={() => setScope(s.key)}
                style={{ marginTop: 3 }}
              />
              <span>
                <b>{s.label}</b>
                {counts[s.key] !== undefined && <span className="muted"> · {counts[s.key]} to request</span>}
                <br />
                <span className="muted" style={{ fontSize: 13 }}>{s.hint}</span>
              </span>
            </label>
          ))}
        </div>

        <label style={{ display: "flex", gap: 10, alignItems: "center", marginTop: 14, cursor: "pointer" }}>
          <input
            type="checkbox"
            checked={includeFuture}
            onChange={(e) => setIncludeFuture(e.target.checked)}
          />
          <span>Also get future releases</span>
        </label>

        <p className="muted" style={{ marginTop: 12, minHeight: 40 }}>
          {error ? (
            <span style={{ color: "var(--danger)" }}>{error}</span>
          ) : !preview ? (
            "Checking the discography…"
          ) : toRequest === 0 ? (
            "Nothing new to request — it's all in your library or already requested."
          ) : (
            <>
              Request <b>{plural(toRequest, "release")}</b>
              {skipped > 0 && <> ({skipped} already in your library or requested)</>}.
            </>
          )}
        </p>

        {confirmLarge && (
          <p style={{ color: "var(--danger)", margin: 0 }}>
            That's {toRequest} releases — a lot to download. Tap again to confirm.
          </p>
        )}

        <div className="actions">
          <button className="btn ghost" onClick={onClose}>
            Cancel
          </button>
          <button
            className="btn primary"
            onClick={submit}
            disabled={!preview || toRequest === 0 || submitting}
          >
            {submitting
              ? "Requesting…"
              : confirmLarge
                ? `Yes, request ${toRequest}`
                : `Request ${toRequest || ""}`.trim()}
          </button>
        </div>
      </div>
    </div>
  );
}
