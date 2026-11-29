import { useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import type { DiscoverCategories, Recommendations, SearchResult } from "../types";
import { MediaRow } from "../components/MediaRow";
import { RequestButton, type ReqState } from "../components/RequestButton";
import { EmptyState, Spinner } from "../components/States";
import { EditionPicker } from "../components/EditionPicker";

export function Discover() {
  const nav = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  // Filter state lives in the URL so navigating away and back restores the selection.
  const genre = searchParams.get("genre");
  const decadeParam = searchParams.get("decade");
  const decade = decadeParam ? parseInt(decadeParam, 10) : null;
  // "For you" swaps the album feed for recommended artists; genre/decade chips
  // don't apply to it, so they're hidden while it's on.
  const forYou = searchParams.get("view") === "foryou";

  const [items, setItems] = useState<SearchResult[]>([]);
  const [cats, setCats] = useState<DiscoverCategories>({ genres: [], decades: [] });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [reqState, setReqState] = useState<Record<string, ReqState>>({});
  const [picking, setPicking] = useState<SearchResult | null>(null);

  const filtered = genre !== null || decade !== null;

  const setFilter = (g: string | null, d: number | null) => {
    const params: Record<string, string> = {};
    if (g) params.genre = g;
    if (d != null) params.decade = String(d);
    setSearchParams(params, { replace: true });
  };

  useEffect(() => {
    if (forYou) return;
    let alive = true;
    setLoading(true);
    Promise.all([api.discover(genre, decade), api.discoverCategories(genre, decade)])
      .then(([list, c]) => {
        if (!alive) return;
        setItems(list);
        setCats(c);
        setError(null);
      })
      .catch((e: unknown) => alive && setError(e instanceof Error ? e.message : "Couldn't load Discover"))
      .finally(() => alive && setLoading(false));
    return () => {
      alive = false;
    };
  }, [genre, decade, forYou]);

  // Choose the edition first (the picker skips itself when there's only one).
  const startRequest = (r: SearchResult) => {
    setReqState((s) => ({ ...s, [r.foreignId]: "loading" }));
    setPicking(r);
  };

  const request = async (r: SearchResult, releaseForeignId?: string) => {
    setReqState((s) => ({ ...s, [r.foreignId]: "loading" }));
    try {
      const res = await api.request({ type: "album", foreignId: r.foreignId, releaseForeignId });
      setReqState((s) => ({ ...s, [r.foreignId]: res.status === "error" ? "error" : "done" }));
    } catch {
      setReqState((s) => ({ ...s, [r.foreignId]: "error" }));
    }
  };

  return (
    <>
      <div className="chips" style={{ marginBottom: 14 }}>
        <button
          className={"chip" + (forYou ? " on" : "")}
          onClick={() => setSearchParams(forYou ? {} : { view: "foryou" }, { replace: true })}
        >
          For you
        </button>
        <button className={"chip" + (!filtered && !forYou ? " on" : "")} onClick={() => setFilter(null, null)}>
          New
        </button>
        {!forYou && cats.decades.map((d) => (
          <button key={"d" + d} className={"chip" + (decade === d ? " on" : "")} onClick={() => setFilter(genre, decade === d ? null : d)}>
            {d}s
          </button>
        ))}
        {!forYou && cats.genres.map((g) => (
          <button key={"g" + g} className={"chip" + (genre === g ? " on" : "")} onClick={() => setFilter(genre === g ? null : g, decade)}>
            {g}
          </button>
        ))}
      </div>

      {forYou ? (
        <ForYou />
      ) : loading ? (
        <Spinner />
      ) : error && items.length === 0 ? (
        <EmptyState icon="☁️" title="Couldn't load Discover" message={error} />
      ) : items.length === 0 ? (
        <EmptyState
          icon="🧭"
          title={filtered ? "Nothing in this category" : "Nothing new yet"}
          message={
            filtered
              ? "No unowned albums here right now. Try another genre or decade."
              : "New releases from artists in your library will show up here."
          }
        />
      ) : (
        <div className="card stack" style={{ padding: 0 }}>
          {items.map((a) => (
            <MediaRow
              key={a.foreignId}
              imageUrl={a.imageUrl}
              title={a.title}
              subtitle={[a.artist, a.year].filter(Boolean).join(" · ")}
              onClick={
                a.artistForeignId
                  ? () => nav(`/artist/${encodeURIComponent(a.artistForeignId!)}?name=${encodeURIComponent(a.artist ?? "")}`)
                  : undefined
              }
              trailing={
                a.inLibrary ? (
                  <span className="statuschip available">In library</span>
                ) : (
                  <RequestButton
                    inLibrary={false}
                    requested={a.requested}
                    state={reqState[a.foreignId] ?? "idle"}
                    onClick={() => startRequest(a)}
                  />
                )
              }
            />
          ))}
        </div>
      )}

      {picking && (
        <EditionPicker
          foreignId={picking.foreignId}
          title={[picking.title, picking.artist].filter(Boolean).join(" · ")}
          onPick={(rel) => {
            const r = picking;
            setPicking(null);
            request(r, rel);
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

/** "Because you have X" — artists similar to ones in your library. The server
 * builds the list in the background; while the first build runs we poll. */
function ForYou() {
  const nav = useNavigate();
  const [data, setData] = useState<Recommendations | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    let timer: number | undefined;
    const load = () =>
      api
        .recommendations()
        .then((r) => {
          if (!alive) return;
          setData(r);
          setError(null);
          if (r.building) timer = window.setTimeout(load, 4000);
        })
        .catch((e: unknown) => alive && setError(e instanceof Error ? e.message : "Couldn't load recommendations"));
    load();
    return () => {
      alive = false;
      if (timer) window.clearTimeout(timer);
    };
  }, []);

  if (error && !data) return <EmptyState icon="☁️" title="Couldn't load recommendations" message={error} />;
  if (!data) return <Spinner />;
  if (data.items.length === 0) {
    if (data.building)
      return (
        <EmptyState
          icon="🔭"
          title="Finding artists for you…"
          message="Looking for artists similar to the ones in your library. This takes a minute the first time."
          action={<Spinner />}
        />
      );
    return (
      <EmptyState
        icon="🧭"
        title={data.enabled ? "No recommendations yet" : "Recommendations are off"}
        message={
          data.enabled
            ? "Once you have some music downloaded, artists similar to it will show up here."
            : "Recommendations are turned off on this server."
        }
      />
    );
  }
  return (
    <div className="card stack" style={{ padding: 0 }}>
      {data.items.map(({ artist, because }) => (
        <MediaRow
          key={artist.foreignId}
          imageUrl={artist.imageUrl}
          title={artist.title}
          subtitle={because.length ? `Because you have ${because.join(", ")}` : undefined}
          onClick={() => nav(`/artist/${encodeURIComponent(artist.foreignId)}?name=${encodeURIComponent(artist.title)}`)}
        />
      ))}
    </div>
  );
}
