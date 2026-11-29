import { useEffect, useState } from "react";
import { api } from "../api";
import type { Edition } from "../types";

/**
 * Choose which edition of an album to download before requesting it (or to
 * switch a pending request to). Fetches the album's editions; when there's only
 * one (or the lookup fails) and `autoSingle` is on, it skips the dialog and
 * calls `onPick()` straight away so the backend's default applies.
 */
export function EditionPicker({
  foreignId,
  title,
  current,
  autoSingle = true,
  confirmLabel = "Request",
  onPick,
  onCancel,
}: {
  foreignId: string;
  title: string;
  current?: string | null; // the request's chosen release (change mode)
  autoSingle?: boolean;
  confirmLabel?: string;
  onPick: (releaseForeignId?: string) => void;
  onCancel: () => void;
}) {
  const [editions, setEditions] = useState<Edition[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [choice, setChoice] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    api
      .albumEditions(foreignId)
      .then((list) => {
        if (!alive) return;
        if (autoSingle && list.length <= 1) {
          onPick();
          return;
        }
        setEditions(list);
        const pre =
          list.find((e) => current && e.representativeReleaseId === current) ??
          list.find((e) => e.recommended) ??
          list[0];
        setChoice(pre?.representativeReleaseId ?? null);
      })
      .catch((e: unknown) => {
        if (!alive) return;
        if (autoSingle) onPick(); // can't list editions — request with the default
        else setError(e instanceof Error ? e.message : "Couldn't load editions");
      });
    return () => {
      alive = false;
    };
  }, [foreignId]);

  // Nothing to show while loading in request mode (the Request button spins).
  if (editions === null && !error && autoSingle) return null;

  return (
    <div className="backdrop" onClick={onCancel}>
      <div className="dialog" onClick={(e) => e.stopPropagation()} role="dialog" aria-label="Choose edition">
        <h3>Choose edition</h3>
        <p className="muted" style={{ margin: 0 }}>{title}</p>
        {error ? (
          <p className="muted">{error}</p>
        ) : editions === null ? (
          <p className="muted">Loading editions…</p>
        ) : (
          <ul className="editions">
            {editions.map((e) => {
              const on = choice === e.representativeReleaseId;
              const why = [
                e.countries.join(", "),
                `${e.releaseCount} release${e.releaseCount === 1 ? "" : "s"}`,
              ]
                .filter(Boolean)
                .join(" · ");
              return (
                <li key={e.key}>
                  <label className={"edition" + (on ? " on" : "")}>
                    <input
                      type="radio"
                      name="edition"
                      checked={on}
                      onChange={() => setChoice(e.representativeReleaseId)}
                    />
                    <span>
                      <span className="what">{e.label}</span>
                      {e.recommended && <span className="badge">Recommended</span>}
                      <div className="why">{why}</div>
                    </span>
                  </label>
                </li>
              );
            })}
          </ul>
        )}
        <div className="actions">
          <button className="btn ghost" onClick={onCancel}>
            Cancel
          </button>
          <button
            className="btn primary"
            disabled={!choice}
            onClick={() => choice && onPick(choice)}
          >
            {confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
