"""'Because you have X' recommendations.

Similar artists come from ListenBrainz's labs API (public, no key, keyed by
MusicBrainz artist id — the same id Lidarr uses as `foreignArtistId`), with an
optional Last.fm `artist.getSimilar` fallback when LASTFM_API_KEY is set.

Each seed's lookup is cached for a week in SQLite (`similar_cache`), so the
daily rebuild normally makes no network calls at all. The rebuild runs in the
background (startup + every 24h); the endpoint only ever serves its result.
"""
import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

from . import config, db, images, lidarr

log = logging.getLogger("lidseeker")

VARIOUS_ARTISTS_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"

_LB_URL = "https://labs.api.listenbrainz.org/similar-artists/json"
_LASTFM_URL = "https://ws.audioscrobbler.com/2.0/"

CACHE_TTL = timedelta(days=7)
REFRESH_SECONDS = 24 * 3600
RETRY_FAILED_BUILD_SECONDS = 300   # a failed build (Lidarr down) is retried on demand
MAX_SEEDS = 40
MAX_ITEMS = 60
MAX_BECAUSE = 3
SIMILAR_LIMIT = 20                 # artist page row
FETCH_CONCURRENCY = 2
FETCH_DELAY_SECONDS = 0.5          # pause after each real upstream call (be polite)
_LIBRARY_TTL = 600.0

_http: Optional[httpx.AsyncClient] = None
_transport: Optional[httpx.AsyncBaseTransport] = None   # tests inject a MockTransport


def _get_http() -> httpx.AsyncClient:
    global _http
    if _http is None or _http.is_closed:
        _http = httpx.AsyncClient(
            timeout=20.0,
            headers={"User-Agent": config.MUSICBRAINZ_USER_AGENT},
            transport=_transport,
        )
    return _http


async def aclose() -> None:
    global _http
    if _http is not None and not _http.is_closed:
        await _http.aclose()
    _http = None


# --------------------------------------------------------------------------
# Upstream parsing
# --------------------------------------------------------------------------
def _clean(out: list[dict]) -> list[dict]:
    """Drop rows without an id, Various Artists, and duplicates; keep order."""
    seen: set[str] = set()
    res = []
    for a in out:
        mbid = a.get("mbid")
        if not mbid or mbid == VARIOUS_ARTISTS_MBID or mbid in seen:
            continue
        seen.add(mbid)
        res.append(a)
    return res


def parse_listenbrainz(payload) -> list[dict]:
    """ListenBrainz labs similar-artists → [{mbid, name, score 0..1}].

    The endpoint returns a flat list of {artist_mbid, name, score, ...} (scores
    are raw co-listen counts); older deployments wrapped it as
    [{"type": "dataset", "data": [...]}]. Scores are normalised to the top hit
    so seeds with huge and tiny listen counts weigh the same."""
    rows = payload if isinstance(payload, list) else []
    if rows and isinstance(rows[0], dict) and "data" in rows[0] and "artist_mbid" not in rows[0]:
        rows = [r for block in rows for r in (block.get("data") or [])]
    items = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        try:
            score = float(r.get("score") or 0)
        except (TypeError, ValueError):
            score = 0.0
        items.append({"mbid": r.get("artist_mbid"), "name": r.get("name"), "score": score})
    items = [i for i in _clean(items) if i["name"]]
    top = max((i["score"] for i in items), default=0.0)
    for i in items:
        i["score"] = round(i["score"] / top, 4) if top > 0 else 0.0
    return items


def parse_lastfm(payload) -> list[dict]:
    """Last.fm artist.getSimilar → [{mbid, name, score 0..1}] (score = `match`)."""
    if not isinstance(payload, dict):
        return []
    rows = (payload.get("similarartists") or {}).get("artist") or []
    if isinstance(rows, dict):   # a single result comes back as an object
        rows = [rows]
    items = []
    for r in rows:
        try:
            score = float(r.get("match") or 0)
        except (TypeError, ValueError):
            score = 0.0
        items.append({"mbid": r.get("mbid") or None, "name": r.get("name"), "score": score})
    return [i for i in _clean(items) if i["name"]]


async def _fetch_listenbrainz(mbid: str) -> Optional[list[dict]]:
    try:
        r = await _get_http().get(_LB_URL, params={
            "artist_mbids": mbid, "algorithm": config.LISTENBRAINZ_SIMILAR_ALGORITHM,
        })
        r.raise_for_status()
        return parse_listenbrainz(r.json())
    except (httpx.HTTPError, ValueError) as e:
        log.info("ListenBrainz similar-artists failed for %s: %s", mbid, e)
        return None


async def _fetch_lastfm(mbid: str) -> Optional[list[dict]]:
    if not config.LASTFM_API_KEY:
        return None
    try:
        r = await _get_http().get(_LASTFM_URL, params={
            "method": "artist.getsimilar", "mbid": mbid, "api_key": config.LASTFM_API_KEY,
            "format": "json", "limit": 100,
        })
        r.raise_for_status()
        data = r.json()
        if isinstance(data, dict) and data.get("error"):
            # Error 6 = artist not found — a real "no data" answer, not an outage.
            return [] if data.get("error") == 6 else None
        return parse_lastfm(data)
    except (httpx.HTTPError, ValueError) as e:
        log.info("Last.fm getSimilar failed for %s: %s", mbid, e)
        return None


async def _fetch_similar(mbid: str) -> Optional[list[dict]]:
    """ListenBrainz first; Last.fm when it errors or comes back empty. None
    means every source failed (don't cache that — try again next build)."""
    lb = await _fetch_listenbrainz(mbid)
    if lb:
        return lb
    fm = await _fetch_lastfm(mbid)
    if fm:
        return fm
    if lb is not None or fm is not None:
        return []   # a source answered, it just knows nothing similar
    return None


def _fresh(fetched_at: str) -> bool:
    try:
        t = datetime.fromisoformat(fetched_at)
    except ValueError:
        return False
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - t < CACHE_TTL


async def similar_artists(mbid: str) -> tuple[list[dict], bool]:
    """Similar artists for one MBID, cache-first. Returns (items, fetched) where
    `fetched` says a real upstream call was made (callers throttle on it).
    On upstream failure a stale cached copy beats nothing."""
    cached = db.get_similar_cache(mbid)
    if cached and _fresh(cached[1]):
        return cached[0], False
    fetched = await _fetch_similar(mbid)
    if fetched is None:
        return (cached[0] if cached else []), True
    db.put_similar_cache(mbid, fetched)
    return fetched, True


# --------------------------------------------------------------------------
# Library
# --------------------------------------------------------------------------
_library_cache: tuple[float, list[dict]] = (0.0, [])


async def _library_artists() -> list[dict]:
    """Raw Lidarr /artist rows (statistics.trackFileCount, added, …)."""
    global _library_cache
    async with lidarr._client() as c:
        r = await c.get("/artist")
        r.raise_for_status()
        rows = r.json()
    _library_cache = (time.monotonic(), rows)
    return rows


async def _library_cached() -> list[dict]:
    ts, rows = _library_cache
    if rows and time.monotonic() - ts < _LIBRARY_TTL:
        return rows
    return await _library_artists()


def _track_files(a: dict) -> int:
    return int((a.get("statistics") or {}).get("trackFileCount") or 0)


def pick_seeds(artists: list[dict], n: int = MAX_SEEDS) -> list[dict]:
    """Up to `n` seeds: half the artists you own the most tracks by, the rest the
    most recently added (so new tastes show up quickly). Artists with nothing
    downloaded and Various Artists aren't seeds."""
    pool = [
        a for a in artists
        if a.get("foreignArtistId") and a.get("foreignArtistId") != VARIOUS_ARTISTS_MBID
        and _track_files(a) > 0
    ]
    by_tracks = sorted(pool, key=lambda a: -_track_files(a))
    by_added = sorted(pool, key=lambda a: a.get("added") or "", reverse=True)
    seeds: list[dict] = []
    seen: set[str] = set()
    for a in by_tracks[: n // 2] + by_added:
        if len(seeds) >= n:
            break
        if a["foreignArtistId"] not in seen:
            seen.add(a["foreignArtistId"])
            seeds.append(a)
    return seeds


def artist_result(mbid: str, name: str, in_library: bool = False) -> dict:
    """A SearchResult-shaped artist (imageUrl filled in later by _attach_images)."""
    return {
        "type": "artist", "foreignId": mbid, "title": name, "artist": None, "year": None,
        "albumType": None, "imageUrl": None, "inLibrary": in_library, "requested": False,
    }


def aggregate(seed_results: list[tuple[str, list[dict]]], library_mbids: set[str],
              limit: int = MAX_ITEMS) -> list[dict]:
    """Merge every seed's similar list. score = summed similarity × number of seeds
    that suggested it, so an artist similar to several things you own beats one
    that's a close match to a single seed. `because` = the (up to 3) seeds with
    the strongest link."""
    acc: dict[str, dict] = {}
    for seed_name, similar in seed_results:
        for s in similar:
            mbid = s.get("mbid")
            if not mbid or mbid in library_mbids or mbid == VARIOUS_ARTISTS_MBID:
                continue
            e = acc.setdefault(mbid, {"name": s.get("name"), "sum": 0.0, "seeds": {}})
            sim = float(s.get("score") or 0)
            e["sum"] += sim
            e["seeds"][seed_name] = max(sim, e["seeds"].get(seed_name, 0.0))
    out = []
    for mbid, e in acc.items():
        because = sorted(e["seeds"].items(), key=lambda kv: -kv[1])[:MAX_BECAUSE]
        out.append({
            "artist": artist_result(mbid, e["name"] or "Unknown artist"),
            "because": [name for name, _ in because],
            "score": round(e["sum"] * len(e["seeds"]), 4),
        })
    out.sort(key=lambda x: (-x["score"], x["artist"]["title"].lower()))
    return out[:limit]


# --------------------------------------------------------------------------
# Background build + served state
# --------------------------------------------------------------------------
_items: list[dict] = []
_built_at: Optional[str] = None
# monotonic() time of the last build attempt; None = never tried. (Not 0.0:
# monotonic() counts from boot, so on a freshly booted host it is below the
# retry window and a 0.0 sentinel would block the first retry.)
_last_attempt: Optional[float] = None
_build_task: Optional[asyncio.Task] = None


def building() -> bool:
    return _build_task is not None and not _build_task.done()


async def build() -> list[dict]:
    """Rebuild the recommendation list. Keeps the previous result on failure."""
    global _items, _built_at, _last_attempt
    _last_attempt = time.monotonic()
    try:
        library = await _library_artists()
    except httpx.HTTPError as e:
        log.warning("recommendations: couldn't read the Lidarr library: %s", e)
        return _items
    library_mbids = {a.get("foreignArtistId") for a in library if a.get("foreignArtistId")}
    seeds = pick_seeds(library)
    sem = asyncio.Semaphore(FETCH_CONCURRENCY)

    async def one(seed: dict) -> tuple[str, list[dict]]:
        async with sem:
            similar, fetched = await similar_artists(seed["foreignArtistId"])
            if fetched:
                await asyncio.sleep(FETCH_DELAY_SECONDS)
        return seed.get("artistName") or "", similar

    results = await asyncio.gather(*(one(s) for s in seeds))
    items = aggregate(list(results), library_mbids)
    await _attach_images([it["artist"] for it in items])
    _items = items
    _built_at = datetime.now(timezone.utc).isoformat()
    log.info("recommendations: %d artists from %d seeds", len(_items), len(seeds))
    # Pre-fetch the thumbnails so the For you list is instant on first open.
    asyncio.create_task(images.warm(it["artist"].get("imageUrl") for it in _items))
    return _items


async def _attach_images(artists: list[dict]) -> None:
    """Fill imageUrl on SearchResult-shaped artists: from the Lidarr library
    row when we have the artist, else the metadata server (cached)."""
    if not artists:
        return
    try:
        lib = {a.get("foreignArtistId"): a for a in await _library_cached()}
    except httpx.HTTPError:
        lib = {}
    missing = []
    for a in artists:
        row = lib.get(a["foreignId"])
        url = lidarr._best_image(row.get("images", []), "artist") if row else None
        if url:
            a["imageUrl"] = url
        else:
            missing.append(a["foreignId"])
    if missing:
        try:
            found = await lidarr.artist_images(missing)
        except Exception:  # noqa: BLE001 — pictures are best-effort
            log.exception("recommendations: artist image lookup failed")
            return
        for a in artists:
            if not a.get("imageUrl") and found.get(a["foreignId"]):
                a["imageUrl"] = found[a["foreignId"]]


def start_build() -> None:
    """Kick a background build unless one is already running."""
    global _build_task
    if not config.RECOMMENDATIONS_ENABLED or building():
        return
    _build_task = asyncio.create_task(_safe_build())


async def _safe_build() -> None:
    try:
        await build()
    except Exception:  # noqa: BLE001 — a background task must never die loudly
        log.exception("recommendations build failed")


async def refresh_loop() -> None:
    """Build at startup, then every 24h. Started from the app lifespan."""
    if not config.RECOMMENDATIONS_ENABLED:
        return
    while True:
        start_build()
        if _build_task is not None:
            await asyncio.shield(_build_task)
        await asyncio.sleep(REFRESH_SECONDS)


def recommendations() -> dict:
    """What GET /api/recommendations serves: the cached list, plus whether a
    build is still running (first build after startup). If the last build never
    succeeded (Lidarr was down) and it's been a while, quietly try again."""
    if not config.RECOMMENDATIONS_ENABLED:
        return {"enabled": False, "building": False, "items": [], "updatedAt": None}
    if (_built_at is None and not building()
            and (_last_attempt is None
                 or time.monotonic() - _last_attempt > RETRY_FAILED_BUILD_SECONDS)):
        start_build()
    return {"enabled": True, "building": building(), "items": _items, "updatedAt": _built_at}


async def similar_for_artist(mbid: str, limit: int = SIMILAR_LIMIT) -> list[dict]:
    """Similar artists for the artist page, each flagged `inLibrary`."""
    if not config.RECOMMENDATIONS_ENABLED:
        return []
    similar, _ = await similar_artists(mbid)
    try:
        library = {a.get("foreignArtistId") for a in await _library_cached()}
    except httpx.HTTPError:
        library = set()
    out = []
    for s in similar:
        if s["mbid"] == mbid:
            continue
        out.append(artist_result(s["mbid"], s["name"], s["mbid"] in library))
        if len(out) >= limit:
            break
    await _attach_images(out)
    return out
