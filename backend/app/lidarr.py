"""Async client wrapping the Lidarr v1 endpoints lidseeker uses.

Lidarr is artist-centric: to "request an album" we ensure its artist exists in
the library (added with no albums monitored), then monitor just the requested
album. Soularr's own cycle then searches slskd for monitored+missing albums.
"""
import asyncio
import contextlib
import time
import uuid
from collections import Counter
from datetime import date
from typing import Optional

import httpx

from . import config, db

_API = f"{config.LIDARR_URL}/api/v1"
_HEADERS = {"X-Api-Key": config.LIDARR_API_KEY}

# Cover-type preference per result kind.
_IMAGE_PREF = {
    "album": ("cover", "disc"),
    "artist": ("poster", "fanart", "cover", "banner"),
}

# One shared, connection-pooled client for the whole app instead of a fresh
# TCP+TLS handshake per call. Created lazily inside the running loop and reused;
# `_client()` stays an `async with` context manager but no longer closes the
# client on exit, so existing call-sites are unchanged.
_shared_client: Optional[httpx.AsyncClient] = None


def _get_client() -> httpx.AsyncClient:
    global _shared_client
    if _shared_client is None or _shared_client.is_closed:
        _shared_client = httpx.AsyncClient(base_url=_API, headers=_HEADERS, timeout=30.0)
    return _shared_client


@contextlib.asynccontextmanager
async def _client():
    yield _get_client()


async def aclose() -> None:
    """Close the shared client on app shutdown."""
    global _shared_client
    if _shared_client is not None and not _shared_client.is_closed:
        await _shared_client.aclose()
    _shared_client = None


# --------------------------------------------------------------------------
# Image normalization
# --------------------------------------------------------------------------
def _best_image(images: list, kind: str) -> Optional[str]:
    """Return the absolute source URL for an album/artist image.

    Lidarr gives each image a `remoteUrl` on images.lidarr.audio (album covers
    and fanart.tv artist photos); its local /MediaCover paths need a UI session,
    so they're never used. API responses then rewrite this to a cached
    thumbnail (app/images.py)."""
    if not images:
        return None
    by_type = {img.get("coverType"): img for img in images}
    chosen = None
    for pref in _IMAGE_PREF.get(kind, ()):
        if pref in by_type:
            chosen = by_type[pref]
            break
    if chosen is None:
        chosen = images[0]

    remote = chosen.get("remoteUrl") or ""
    return remote if remote.startswith("http") else None


def _year(date_str: Optional[str]) -> Optional[int]:
    # Lidarr uses 0001-01-01 for "unknown" — treat anything implausible as no year
    # rather than showing "· 1" in the app.
    if date_str and len(date_str) >= 4 and date_str[:4].isdigit():
        y = int(date_str[:4])
        return y if y >= 1900 else None
    return None


def normalize_artist(item: dict) -> dict:
    return {
        "type": "artist",
        "foreignId": item.get("foreignArtistId"),
        "title": item.get("artistName"),
        "artist": None,
        "year": None,
        "albumType": None,
        "imageUrl": _best_image(item.get("images", []), "artist"),
        "inLibrary": bool(item.get("id")),
    }


def _secondary_names(raw) -> list[str]:
    """Secondary release-group types (Compilation, Live, Remix, …) as plain
    names. Lidarr's /album gives strings; tolerate {"name": …} objects too."""
    out: list[str] = []
    for t in raw or []:
        name = t.get("name") if isinstance(t, dict) else t
        if name:
            out.append(str(name))
    return out


def normalize_album(item: dict) -> dict:
    artist = item.get("artist", {}) or {}
    # "In library" means we actually HAVE the album (its tracks are downloaded),
    # not merely that Lidarr knows the album row. Once an artist is in the
    # library every album of theirs carries an id, so a bare id is true for the
    # whole discography — only the downloaded file count counts. Rows without
    # statistics (/album/lookup results) are not in the library; search()
    # attaches lookup hits' library statistics first. (Fix by @isaacault, #89.)
    stats = item.get("statistics") or {}
    in_library = (stats.get("trackFileCount") or 0) > 0
    return {
        "type": "album",
        "foreignId": item.get("foreignAlbumId"),
        "title": item.get("title"),
        "artist": artist.get("artistName"),
        "year": _year(item.get("releaseDate")),
        "albumType": item.get("albumType"),
        "secondaryTypes": _secondary_names(item.get("secondaryTypes")),
        # No Lidarr image → Cover Art Archive by release-group MBID (= foreignAlbumId);
        # a 404 there still falls back to the app's placeholder.
        "imageUrl": _best_image(item.get("images", []), "album")
        or _coverart_url(item.get("foreignAlbumId")),
        "inLibrary": in_library,
        "requested": False,   # set by artist_albums via the requests DB
        "artistForeignId": artist.get("foreignArtistId"),
    }


# --------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------
async def _album_lookup(c, term: str) -> list[dict]:
    r = await c.get("/album/lookup", params={"term": term})
    r.raise_for_status()
    items = r.json()
    await _attach_album_statistics(c, items)
    return items


async def _attach_album_statistics(c, items: list[dict]) -> None:
    """/album/lookup carries an id for every album Lidarr knows (the whole
    discography of any library artist) but never statistics. Fetch those ids'
    library rows in one call so normalize_album can tell owned from merely
    known. On failure the rows stay stat-less and show as requestable."""
    ids = [x["id"] for x in items if x.get("id") and x.get("statistics") is None]
    if not ids:
        return
    try:
        r = await c.get("/album", params=[("albumIds", i) for i in ids])
        r.raise_for_status()
        stats = {a.get("id"): a.get("statistics") for a in r.json()}
    except (httpx.HTTPError, ValueError):
        return
    for x in items:
        if x.get("id") in stats:
            x["statistics"] = stats[x["id"]]


_TYPE_RANK = {"Album": 0, "EP": 1, "Single": 2}


def _album_score(item: dict, q: str) -> tuple:
    """Sort key (lower = better) for album search results.

    Lidarr's album/lookup is a loose text match, so searching an artist name
    surfaces any release with that word in its title (bootlegs, covers, other
    artists' songs called "Radiohead") ahead of the real records. Prefer: the
    artist matching the query, then plain studio releases over live/compilation,
    albums over EPs over singles, then the more-rated (better known) release.
    """
    artist = _norm_text((item.get("artist") or {}).get("artistName"))
    title = _norm_text(item.get("title"))
    artist_hit = 0 if artist == q else (1 if title == q else 2)
    secondary = 1 if item.get("secondaryTypes") else 0
    type_rank = _TYPE_RANK.get(item.get("albumType") or "", 3)
    votes = (item.get("ratings") or {}).get("votes") or 0
    return (artist_hit, secondary, type_rank, -votes)


async def search(term: str, kind: str) -> list[dict]:
    if kind == "artist":
        async with _client() as c:
            r = await c.get("/artist/lookup", params={"term": term})
            r.raise_for_status()
            return [normalize_artist(x) for x in r.json()]

    q = _norm_text(term)
    async with _client() as c:
        items, artists = await asyncio.gather(
            _album_lookup(c, term),
            c.get("/artist/lookup", params={"term": term}),
            return_exceptions=True,
        )
    if isinstance(items, BaseException):
        raise items
    items.sort(key=lambda x: _album_score(x, q))
    results = [normalize_album(x) for x in items]

    # album/lookup only returns a handful of loose matches and often misses an
    # artist's actual albums entirely. When the query IS an artist's name, lead
    # with that artist's own albums + EPs.
    top: list[dict] = []
    artist_hits: list[dict] = []
    if not isinstance(artists, BaseException):
        try:
            artists.raise_for_status()
            artist_hits = artists.json()[:5]
        except (httpx.HTTPError, ValueError):
            artist_hits = []
    if artist_hits:
        exact = next(
            (a for a in artist_hits if _norm_text(a.get("artistName")) == q),
            None,
        )
        if exact and exact.get("foreignArtistId"):
            try:
                top = [
                    a for a in await artist_albums(exact["foreignArtistId"])
                    if a.get("albumType") in _BROWSE_ALBUM_TYPES
                ]
            except httpx.HTTPError:
                top = []
            top.sort(key=lambda a: (_TYPE_RANK.get(a.get("albumType") or "", 3),
                                    -(a.get("year") or 0)))
    seen = {a["foreignId"] for a in top}
    return top + [a for a in results if a["foreignId"] not in seen]


# --------------------------------------------------------------------------
# Track search (MusicBrainz)
# --------------------------------------------------------------------------
# Lidarr has no track lookup, but a song's parent album is all we need: the
# MusicBrainz recording search returns each track's release-groups, and a
# release-group MBID IS Lidarr's foreignAlbumId. So a track result carries its
# album's foreignId and a normal album request takes it from there.
_MB_URL = "https://musicbrainz.org/ws/2"
# MusicBrainz requires a descriptive User-Agent with contact info.
_MB_HEADERS = {"User-Agent": config.MUSICBRAINZ_USER_AGENT}
# Prefer a real studio album over compilations/live/soundtrack pressings.
_RG_TYPE_RANK = {"Album": 0, "EP": 1, "Single": 2}


def _norm_text(s: Optional[str]) -> str:
    import re
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _pick_release_group(rec: dict) -> Optional[dict]:
    """Choose the best parent release-group for a recording: prefer an official
    primary Album/EP with no compilation/live secondary types, earliest first."""
    best = None
    best_key = None
    for rel in rec.get("releases", []):
        rg = rel.get("release-group") or {}
        rg_id = rg.get("id")
        if not rg_id:
            continue
        primary = rg.get("primary-type") or ""
        secondary = rg.get("secondary-types") or []
        rank = _RG_TYPE_RANK.get(primary, 9)
        # Penalise compilations/live/soundtracks so the canonical album wins,
        # and bootleg/promo pressings harder still.
        penalty = 0 if not secondary else 5
        if rel.get("status") not in (None, "Official"):
            penalty += 10
        rg_date = rel.get("date") or rg.get("first-release-date") or "9999"
        key = (rank + penalty, rg_date)
        if best_key is None or key < best_key:
            best_key, best = key, {
                "id": rg_id,
                "title": rg.get("title") or rel.get("title"),
                "primary": primary,
                "date": rg_date,
                "rank": key,
            }
    return best


async def search_tracks(term: str, limit: int = 25) -> list[dict]:
    """Search individual songs via MusicBrainz; each result points at the album
    it belongs to so the existing album request flow can fulfil it."""
    params = {"query": term, "fmt": "json", "limit": limit}
    try:
        async with httpx.AsyncClient(timeout=20.0, headers=_MB_HEADERS) as c:
            r = await c.get(f"{_MB_URL}/recording", params=params)
            if r.status_code == 503:
                # MusicBrainz rate limit — back off once rather than report
                # "no match" for a song that exists.
                await asyncio.sleep(1.5)
                r = await c.get(f"{_MB_URL}/recording", params=params)
            r.raise_for_status()
            data = r.json()
    except (httpx.HTTPError, ValueError):
        return []

    requested = db.active_request_foreign_ids()
    # Collapse the many recordings of the same song (studio, live, remasters…)
    # into one row, keeping the recording whose best album ranks highest — not
    # just whichever MusicBrainz happened to list first (often a live take).
    best: dict[tuple[str, str], tuple[tuple, dict]] = {}
    for rec in data.get("recordings", []):
        rg = _pick_release_group(rec)
        if not rg:
            continue
        credit = rec.get("artist-credit") or []
        artist_name = credit[0].get("name") if credit else None
        title = rec.get("title")
        dedupe = (_norm_text(title), _norm_text(artist_name))
        prev = best.get(dedupe)
        if prev is not None and prev[0] <= rg["rank"]:
            continue
        best[dedupe] = (rg["rank"], {
            "type": "track",
            "foreignId": rec.get("id"),
            "title": title,
            "artist": artist_name,
            "year": _year(rg.get("date")),
            "albumType": rg.get("primary"),
            "imageUrl": _coverart_url(rg["id"]),
            "inLibrary": False,
            "requested": rg["id"] in requested,
            "albumForeignId": rg["id"],
            "albumTitle": rg.get("title"),
        })
    # dict order = first appearance, so MusicBrainz's relevance order is kept.
    return [row for _rank, row in best.values()]


# A release-group's tracklist never changes, so cache it for the process life.
# Bounded so a long-running server browsing many albums can't grow it forever.
_TRACKLIST_CACHE_MAX = 512
_tracklist_cache: dict[str, list[dict]] = {}


async def album_tracks(foreign_album_id: str) -> list[dict]:
    """Tracklist for an album, by its release-group MBID (works whether or not
    the album is in the Lidarr library, since it comes from MusicBrainz).

    A release-group has many release pressings; pick one canonical official
    release and return its tracks (ordered, multi-disc aware)."""
    if foreign_album_id in _tracklist_cache:
        return _tracklist_cache[foreign_album_id]

    try:
        async with httpx.AsyncClient(timeout=20.0, headers=_MB_HEADERS) as c:
            rg = await c.get(
                f"{_MB_URL}/release-group/{foreign_album_id}",
                params={"inc": "releases", "fmt": "json"},
            )
            rg.raise_for_status()
            releases = rg.json().get("releases", [])
            release_id = _pick_release(releases)
            if not release_id:
                return []
            rel = await c.get(
                f"{_MB_URL}/release/{release_id}",
                params={"inc": "recordings", "fmt": "json"},
            )
            rel.raise_for_status()
            media = rel.json().get("media", [])
    except (httpx.HTTPError, ValueError):
        return []

    out: list[dict] = []
    for medium in media:
        medium_no = medium.get("position") or 1
        for t in medium.get("tracks", []):
            title = t.get("title") or (t.get("recording") or {}).get("title")
            if not title:
                continue
            length = t.get("length") or (t.get("recording") or {}).get("length")
            out.append({
                "position": t.get("position") or t.get("number") or len(out) + 1,
                "title": title,
                "durationMs": int(length) if length else None,
                "mediumNumber": medium_no,
            })
    if len(_tracklist_cache) >= _TRACKLIST_CACHE_MAX:
        del _tracklist_cache[next(iter(_tracklist_cache))]
    _tracklist_cache[foreign_album_id] = out
    return out


def _pick_release(releases: list[dict]) -> Optional[str]:
    """Choose one release pressing to read the tracklist from: prefer Official,
    then the earliest dated, falling back to the first release available."""
    if not releases:
        return None
    def key(rel: dict):
        official = 0 if (rel.get("status") == "Official") else 1
        return (official, rel.get("date") or "9999")
    return min(releases, key=key).get("id")


async def lookup_album_by_id(foreign_album_id: str) -> Optional[dict]:
    async with _client() as c:
        r = await c.get("/album/lookup", params={"term": f"lidarr:{foreign_album_id}"})
        r.raise_for_status()
        data = r.json()
        return data[0] if data else None


async def lookup_artist_by_id(foreign_artist_id: str) -> Optional[dict]:
    async with _client() as c:
        r = await c.get("/artist/lookup", params={"term": f"lidarr:{foreign_artist_id}"})
        r.raise_for_status()
        data = r.json()
        return data[0] if data else None


async def artist_albums(foreign_artist_id: str) -> list[dict]:
    """Albums for an artist (library if present, else metadata server).

    For a library artist Lidarr only lists the release types its metadata
    profile allows — often Albums only — so its singles and EPs would never show
    up (on the artist page or in "Request all"). Merge in the metadata server's
    discography for anything Lidarr doesn't list; requesting one of those goes
    through request_album's metadata-profile self-heal."""
    existing = await find_library_artist(foreign_artist_id)
    if existing:
        async with _client() as c:
            r = await c.get("/album", params={"artistId": existing["id"]})
            r.raise_for_status()
            albums = [normalize_album(x) for x in r.json()]
        known = {a["foreignId"] for a in albums}
        albums += [a for a in await _metadata_artist_albums(foreign_artist_id)
                   if a["foreignId"] not in known]
        albums.sort(key=lambda x: x["year"] or 0, reverse=True)
    else:
        albums = await _metadata_artist_albums(foreign_artist_id)

    # Lock albums that already have a live request so they can't be re-requested.
    requested = db.active_request_foreign_ids()
    for a in albums:
        if a["foreignId"] in requested:
            a["requested"] = True
    return albums


# Lidarr's own /album/lookup can't list a non-library artist's discography
# (`lidarrid:` returns []). Lidarr itself populates albums after an add via its
# metadata server (SkyHook) — query that directly so browsing works pre-add.
_METADATA_URL = "https://api.lidarr.audio/api/v0.4"
_BROWSE_ALBUM_TYPES = {"Album", "EP"}
# Artist-screen browsing also surfaces singles (shown under a "Singles & EPs" tab).
_ARTIST_BROWSE_TYPES = {"Album", "EP", "Single"}


# Artist photos for artists NOT in the library (recommendations, similar
# artists) come from the metadata server's artist payload. Cached in SQLite:
# a found photo for 30 days, "none found" for 3 days.
_ARTIST_IMAGE_TTL = 30 * 86400
_ARTIST_IMAGE_MISS_TTL = 3 * 86400
_ARTIST_IMAGE_PREF = ("Poster", "Fanart", "Cover", "Banner")


def _safe_mbid(value: Optional[str]) -> Optional[str]:
    """A well-formed MBID rebuilt from the parsed UUID (safe to put in a URL)."""
    try:
        return str(uuid.UUID(value)) if value else None
    except (ValueError, TypeError, AttributeError):
        return None


def _metadata_artist_image(data: dict) -> Optional[str]:
    imgs = data.get("images") or data.get("Images") or []
    by_type = {}
    for i in imgs:
        t = i.get("CoverType") or i.get("coverType")
        u = i.get("Url") or i.get("url") or i.get("remoteUrl")
        if t and u and str(u).startswith("http"):
            by_type.setdefault(str(t).capitalize(), u)
    for pref in _ARTIST_IMAGE_PREF:
        if pref in by_type:
            return by_type[pref]
    return None


def _cache_fresh(fetched_at: str, ttl: int) -> bool:
    from datetime import datetime, timezone
    try:
        t = datetime.fromisoformat(fetched_at)
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - t).total_seconds() < ttl
    except ValueError:
        return False


async def artist_image(foreign_artist_id: Optional[str]) -> Optional[str]:
    """A photo URL for any artist by MBID (cached), or None."""
    mbid = _safe_mbid(foreign_artist_id)
    if not mbid:
        return None
    hit = db.get_artist_image(mbid)
    if hit is not None:
        url, fetched_at = hit
        if _cache_fresh(fetched_at, _ARTIST_IMAGE_TTL if url else _ARTIST_IMAGE_MISS_TTL):
            return url or None
    try:
        async with httpx.AsyncClient(timeout=20.0) as c:
            r = await c.get(f"{_METADATA_URL}/artist/{mbid}")
            if r.status_code == 404:
                db.put_artist_image(mbid, None)
                return None
            r.raise_for_status()
            url = _metadata_artist_image(r.json())
    except (httpx.HTTPError, ValueError):
        return hit[0] or None if hit else None   # stale beats nothing; don't cache errors
    db.put_artist_image(mbid, url)
    return url


async def artist_images(mbids: list[str], concurrency: int = 3) -> dict[str, Optional[str]]:
    """Photos for many artists at once, politely (bounded concurrency)."""
    sem = asyncio.Semaphore(concurrency)

    async def one(m: str) -> tuple[str, Optional[str]]:
        async with sem:
            return m, await artist_image(m)

    return dict(await asyncio.gather(*(one(m) for m in dict.fromkeys(mbids))))


def _coverart_url(release_group_mbid: Optional[str]) -> Optional[str]:
    if not release_group_mbid:
        return None
    # 250 px is plenty for list thumbnails and noticeably quicker from CAA.
    return f"https://coverartarchive.org/release-group/{release_group_mbid}/front-250"


async def _metadata_artist_albums(foreign_artist_id: str) -> list[dict]:
    # The id comes from the client: only ever put a well-formed MBID (rebuilt
    # from the parsed UUID) into the metadata-server URL.
    try:
        mbid = str(uuid.UUID(foreign_artist_id))
    except (ValueError, TypeError, AttributeError):
        return []
    try:
        async with httpx.AsyncClient(timeout=20.0) as c:
            r = await c.get(f"{_METADATA_URL}/artist/{mbid}")
            r.raise_for_status()
            data = r.json()
    except (httpx.HTTPError, ValueError):
        return []
    # Same payload carries the artist's photos — remember one for artist lists.
    db.put_artist_image(mbid, _metadata_artist_image(data))

    name = data.get("artistname") or data.get("artistName")
    out: list[dict] = []
    for a in data.get("Albums") or data.get("albums") or []:
        atype = a.get("Type") or a.get("type")
        statuses = a.get("ReleaseStatuses") or a.get("releaseStatuses") or []
        if atype not in _ARTIST_BROWSE_TYPES or "Official" not in statuses:
            continue
        out.append({
            "type": "album",
            "foreignId": a.get("Id") or a.get("id"),
            "title": a.get("Title") or a.get("title"),
            "artist": name,
            "year": _year(a.get("ReleaseDate") or a.get("releaseDate")),
            "albumType": atype,
            "secondaryTypes": _secondary_names(
                a.get("SecondaryTypes") or a.get("secondaryTypes")),
            # Per-album art isn't in the artist payload, but the foreignId is the
            # release-group MBID, so Cover Art Archive serves the cover directly.
            # Coil loads it; a 404 falls back to the placeholder.
            "imageUrl": _coverart_url(a.get("Id") or a.get("id")),
            "inLibrary": False,
            "requested": False,
            "artistForeignId": foreign_artist_id,
        })
    out.sort(key=lambda x: x["year"] or 0, reverse=True)
    return out


# --------------------------------------------------------------------------
# Discover
# --------------------------------------------------------------------------
# The discover pool (every unowned Album/EP your library artists have) is the
# same /album fetch (~3.7k rows) for both the feed and its category facets, and
# it barely changes minute-to-minute — cache it briefly so flipping between
# category chips doesn't re-hammer Lidarr each tap.
_POOL_TTL = 600.0
_pool_cache: tuple[float, list[tuple[str, list[str], dict]]] = (0.0, [])
_pool_refresh: Optional[asyncio.Task] = None


async def _build_pool() -> list[tuple[str, list[str], dict]]:
    """(releaseDate, genres, raw album) for every released, unowned Album/EP."""
    global _pool_cache
    async with _client() as c:
        r = await c.get("/album")
        r.raise_for_status()
        albums = r.json()
    today = date.today().isoformat()
    pool: list[tuple[str, list[str], dict]] = []
    for a in albums:
        st = a.get("statistics") or {}
        if (st.get("trackFileCount") or 0) > 0:            # already own it
            continue
        if a.get("albumType") not in _BROWSE_ALBUM_TYPES:  # albums/EPs only
            continue
        rel = a.get("releaseDate")
        if not rel or rel[:10] > today:                    # skip undated/future
            continue
        pool.append((rel, a.get("genres") or [], a))
    _pool_cache = (time.monotonic(), pool)
    return pool


async def _discover_pool() -> list[tuple[str, list[str], dict]]:
    """The pool, stale-while-revalidate: the ~3.5k-row /album fetch takes seconds,
    so once warm, serve the cached copy immediately and refresh it in the
    background when it's older than _POOL_TTL. Only a cold start waits."""
    global _pool_refresh
    ts, pool = _pool_cache
    if not pool:
        return await _build_pool()
    if time.monotonic() - ts > _POOL_TTL and (_pool_refresh is None or _pool_refresh.done()):
        _pool_refresh = asyncio.create_task(_build_pool())
    return pool


async def warm_discover() -> None:
    """Prime the Discover pool at startup so the first app open is instant —
    including the cover thumbnails of the default (New) page."""
    try:
        await _build_pool()
        from . import images  # local import: images is only needed here
        await images.warm(a.get("imageUrl") for a in await discover())
    except httpx.HTTPError:
        pass


def _neg_date(rel: str) -> tuple:
    """Sort key that orders ISO dates newest-first under an ascending sort."""
    return tuple(-ord(ch) for ch in rel[:10])


def _decade_of(release_date: str) -> Optional[int]:
    y = _year(release_date)
    if not y or y < 1900:   # guard bogus 0000 dates from sloppy metadata
        return None
    return (y // 10) * 10


async def discover(
    limit: int = 40, genre: Optional[str] = None, decade: Optional[int] = None,
) -> list[dict]:
    """Released-but-unowned albums by artists already in your library.

    No filter → newest first ("new from artists you follow"). With a `genre` or
    `decade` it browses that category by popularity (Lidarr rating votes) so a
    decade shows its best-known records across the whole decade, not just the
    last few months of it.
    """
    pool = await _discover_pool()
    requested = db.active_request_foreign_ids()
    browsing = genre is not None or decade is not None
    scored: list[tuple[tuple, dict]] = []
    for rel, genres, a in pool:
        if genre and genre not in genres:
            continue
        if decade is not None and _decade_of(rel) != decade:
            continue
        norm = normalize_album(a)
        if norm["foreignId"] in requested:
            norm["requested"] = True
        if browsing:
            votes = (a.get("ratings") or {}).get("votes") or 0
            key = (0 if not a.get("secondaryTypes") else 1, -votes, _neg_date(rel))
        else:
            key = (_neg_date(rel),)
        scored.append((key, norm))
    scored.sort(key=lambda x: x[0])
    return [n for _, n in scored[:limit]]


async def discover_categories(
    genre: Optional[str] = None, decade: Optional[int] = None, top_genres: int = 12,
) -> dict:
    """Facets for the Discover chips, each conditioned on the OTHER active axis so
    the chips reflect what actually combines: genre chips are the top genres
    *within the selected decade*, and decade chips are the decades that *contain
    the selected genre*. The active selection itself is always kept in its list
    even if it falls outside the top-N, so a selected chip never disappears."""
    pool = await _discover_pool()
    genre_counts: Counter = Counter()
    decades: set[int] = set()
    for rel, genres, _ in pool:
        d = _decade_of(rel)
        if decade is None or d == decade:               # genres in the chosen decade
            genre_counts.update(genres)
        if (genre is None or genre in genres) and d is not None:  # decades with the chosen genre
            decades.add(d)

    top = [g for g, _ in genre_counts.most_common(top_genres)]
    if genre and genre not in top:
        top.append(genre)
    decade_list = sorted(decades, reverse=True)
    if decade is not None and decade not in decade_list:
        decade_list.append(decade)
        decade_list.sort(reverse=True)
    return {"genres": top, "decades": decade_list}


# --------------------------------------------------------------------------
# Library state + mutations
# --------------------------------------------------------------------------
async def find_library_artist(foreign_artist_id: str) -> Optional[dict]:
    async with _client() as c:
        r = await c.get("/artist")
        r.raise_for_status()
        for a in r.json():
            if a.get("foreignArtistId") == foreign_artist_id:
                return a
    return None


async def add_artist(lookup_artist: dict, monitor: str, search_missing: bool,
                     metadata_profile_id: Optional[int] = None) -> dict:
    """POST a fresh artist into the library.

    `monitorNewItems` MUST track the request scope. Left unset it defaults to
    "all", and the RefreshArtist that follows an album request then re-monitors
    the entire discography — so a single-album request silently grabs every
    album. For an album request (monitor="none") we pin it to "none"; only an
    artist request (monitor="all") wants the whole discography.
    """
    payload = dict(lookup_artist)
    payload.update(
        {
            "qualityProfileId": config.QUALITY_PROFILE_ID,
            "metadataProfileId": metadata_profile_id or config.METADATA_PROFILE_ID,
            "rootFolderPath": config.ROOT_FOLDER_PATH,
            "monitored": True,
            "monitorNewItems": "all" if monitor == "all" else "none",
            "addOptions": {"monitor": monitor, "searchForMissingAlbums": search_missing},
        }
    )
    async with _client() as c:
        r = await c.post("/artist", json=payload)
        r.raise_for_status()
        return r.json()


async def _albums_for_artist_id(artist_id: int) -> list[dict]:
    """Return EVERY album for an artist, paginating through Lidarr's API.
    The default page size is small (~15) — without pagination we'd silently
    miss albums for artists with large discographies.

    Lidarr's /album ignores page/pageSize and returns the whole discography on
    every call, so for an artist with page_size or more albums each "page" is
    the same full list. Stop as soon as a page brings nothing new, or this
    loops forever and runs the process out of memory."""
    all_albums: list[dict] = []
    seen: set = set()
    page = 1
    page_size = 100
    while True:
        async with _client() as c:
            r = await c.get("/album", params={
                "artistId": artist_id, "page": page, "pageSize": page_size,
            })
            r.raise_for_status()
            page_data = r.json()
        if not page_data:
            break
        new = [a for a in page_data if a.get("id") not in seen]
        if not new:
            break
        seen.update(a.get("id") for a in new)
        all_albums.extend(new)
        if len(page_data) < page_size:
            break
        page += 1
    return all_albums


async def _wait_for_album(artist_id: int, foreign_album_id: str,
                          tries: int = 20, delay: float = 1.5) -> Optional[dict]:
    """After adding a new artist Lidarr imports its albums asynchronously."""
    for _ in range(tries):
        for alb in await _albums_for_artist_id(artist_id):
            if alb.get("foreignAlbumId") == foreign_album_id:
                return alb
        await asyncio.sleep(delay)
    return None


async def set_album_monitored(album_ids: list[int], monitored: bool = True) -> None:
    async with _client() as c:
        r = await c.put("/album/monitor", json={"albumIds": album_ids, "monitored": monitored})
        r.raise_for_status()


async def set_artist_monitored(artist_id: int, monitored: bool = True) -> None:
    """Flip the artist's top-level `monitored` flag WITHOUT changing which of its
    albums are monitored. Lidarr only includes albums of *monitored artists* in
    its wanted/missing list (the source Soularr reads), so a requested album on an
    otherwise-unmonitored artist never gets grabbed. This is a plain artist PUT
    with no addOptions, so per-album monitoring is left untouched — only the
    already-monitored album(s) stay wanted, never the whole discography."""
    async with _client() as c:
        r = await c.get(f"/artist/{artist_id}")
        r.raise_for_status()
        artist = r.json()
        if artist.get("monitored") == monitored:
            return
        artist["monitored"] = monitored
        r = await c.put(f"/artist/{artist_id}", json=artist)
        r.raise_for_status()


async def set_artist_monitor_new_items(artist_id: int, value: str = "all") -> None:
    """Set an EXISTING artist's monitorNewItems (future releases). Only ever
    called once the artist is in the library — the add itself always pins
    "none" so adding an artist can't grab its back catalogue."""
    async with _client() as c:
        r = await c.get(f"/artist/{artist_id}")
        r.raise_for_status()
        artist = r.json()
        if artist.get("monitorNewItems") == value:
            return
        artist["monitorNewItems"] = value
        r = await c.put(f"/artist/{artist_id}", json=artist)
        r.raise_for_status()


async def album_search(album_ids: list[int]) -> None:
    async with _client() as c:
        await c.post("/command", json={"name": "AlbumSearch", "albumIds": album_ids})


async def _run_command(name: str, wait: bool = True, timeout: float = 60.0,
                       **fields) -> None:
    """Fire a Lidarr command and (by default) block until it finishes.

    Commands like RefreshArtist run asynchronously; if we don't wait, a refresh
    can complete *after* we've monitored an album and silently revert it. Polling
    the command to completion makes the sequence deterministic."""
    async with _client() as c:
        r = await c.post("/command", json={"name": name, **fields})
        r.raise_for_status()
        cmd_id = r.json().get("id")
        if not wait or not cmd_id:
            return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(1.5)
            rr = await c.get(f"/command/{cmd_id}")
            rr.raise_for_status()
            if rr.json().get("status") in ("completed", "failed", "aborted"):
                return


async def refresh_artist(artist_id: int, timeout: float = 60.0) -> None:
    """Refresh the artist and wait for it to finish (see _run_command)."""
    await _run_command("RefreshArtist", timeout=timeout, artistId=artist_id)


async def _get_album(album_id: int) -> dict:
    async with _client() as c:
        r = await c.get(f"/album/{album_id}")
        r.raise_for_status()
        return r.json()


async def _monitor_album(artist_id: int, album_id: int) -> bool:
    """Monitor exactly one album and build its track list WITHOUT touching any
    other albums on the artist. Safe for artists with a huge, carefully curated
    discography — only the target album is ever monitored or refreshed.

    The trap: Lidarr only builds an album's track list while that album is
    monitored, but with monitorNewItems="none" a RefreshArtist un-monitors a
    "new" album. So we:
      1. Monitor just the target album.
      2. Blocking RefreshArtist → builds its track list (may un-monitor it).
      3. Re-monitor — now it's no longer "new", so it sticks.
    """
    # 1) Monitor just the one album we want — nothing else.
    await set_album_monitored([album_id], True)

    # 2) Refresh to build its track list (blocking — wait for completion).
    await refresh_artist(artist_id)

    # 3) Re-assert: RefreshArtist with monitorNewItems="none" un-monitors
    #    albums that are still "new". Now that we've refreshed, the album is
    #    no longer "new" and this second monitor call sticks permanently.
    await set_album_monitored([album_id], True)

    # Verify: the album should now be monitored with a populated track list.
    album = await _get_album(album_id)
    tracks = (album.get("statistics") or {}).get("trackCount") or 0
    return bool(album.get("monitored") and tracks > 0)


async def ensure_album_monitored(artist_id: int, album_id: int,
                                 release_foreign_id: Optional[str] = None,
                                 release_explicit: bool = True) -> bool:
    """Re-assert monitoring for one requested album if Lidarr's scheduled
    'refresh all' has reverted it. Cheap no-op when it's already correctly set
    up (monitored, track list present, artist on) or already downloading — only
    re-runs the full monitor sequence when a revert is detected. Called on a
    loop until the request is satisfied. With `release_foreign_id` (the chosen
    edition) it also re-pins that release if a refresh switched it back —
    strictly (anyReleaseOk=false) only when `release_explicit`."""
    try:
        album = await _get_album(album_id)
    except httpx.HTTPError:
        return False
    stats = album.get("statistics") or {}
    tracks = stats.get("trackCount") or 0
    files = stats.get("trackFileCount") or 0
    # A loosely pinned edition (anyReleaseOk=true) lets Lidarr import the files
    # as a sibling release. Pinning ours back at that point unlinks them, the
    # album looks missing again and the download client grabs it again, on
    # every loop. Once files are linked, Lidarr's pick stands.
    if not release_explicit and files > 0:
        return True
    if release_foreign_id and not _release_applied(album, release_foreign_id,
                                                   release_explicit):
        try:
            await set_album_release(album_id, release_foreign_id, strict=release_explicit)
        except httpx.HTTPError:
            return False
    # Already downloading/done, or correctly wanted with its tracks → leave it.
    if files > 0:
        return True
    if album.get("monitored") and tracks > 0:
        try:
            async with _client() as c:
                r = await c.get(f"/artist/{artist_id}")
                r.raise_for_status()
                if r.json().get("monitored"):
                    return True
        except httpx.HTTPError:
            return False
    # Reverted (un-monitored, tracks purged, or artist flipped off).
    # Re-apply: ensure the artist is ON, then monitor just this one album.
    await set_artist_monitored(artist_id, True)
    ok = await _monitor_album(artist_id, album_id)
    if release_foreign_id:
        await set_album_release(album_id, release_foreign_id, strict=release_explicit)
    return ok


# --------------------------------------------------------------------------
# Metadata-profile self-heal
# --------------------------------------------------------------------------
# A Lidarr metadata profile filters which release groups an artist gets: the
# common "Album + Studio only" profile hides every single, EP, live album and
# soundtrack, so requesting one never materialises it under the artist. These
# helpers find (or create) a profile allowing every album type and move the
# artist onto it — without letting the extra albums that appear get monitored.
ALL_TYPES_PROFILE_NAME = "Lidseeker (all types)"
_all_types_profile_id: Optional[int] = None

# One lock per artist (keyed by MusicBrainz artist id, so it also covers adding
# a new artist) around the add / profile-switch / monitor sequence: two
# requests for the same artist must not interleave a profile switch with the
# other's monitoring.
_artist_locks: dict[str, asyncio.Lock] = {}


def _artist_lock(key: str) -> asyncio.Lock:
    lock = _artist_locks.get(key)
    if lock is None:
        lock = _artist_locks[key] = asyncio.Lock()
    return lock


def _type_name(t) -> str:
    """Album types come as plain strings on album lookups and as {id, name}
    (wrapped in {albumType: ...} / {releaseStatus: ...}) on profiles."""
    if isinstance(t, dict):
        for k in ("albumType", "releaseStatus"):
            if k in t:
                return _type_name(t[k])
        return str(t.get("name") or "")
    return str(t or "")


def _allowed_names(profile: dict, key: str) -> set[str]:
    return {
        _type_name(item).lower()
        for item in (profile.get(key) or [])
        if item.get("allowed")
    }


def _all_names(profile: dict, key: str) -> set[str]:
    return {_type_name(item).lower() for item in (profile.get(key) or [])}


def profile_allows(profile: dict, album_type: Optional[str],
                   secondary_types: list) -> bool:
    """Does this metadata profile let an album of this primary type +
    secondary types through? No secondary types counts as "Studio"."""
    primary = _allowed_names(profile, "primaryAlbumTypes")
    secondary = _allowed_names(profile, "secondaryAlbumTypes")
    if (album_type and album_type.lower() not in primary
            and album_type.lower() in _all_names(profile, "primaryAlbumTypes")):
        return False
    known = _all_names(profile, "secondaryAlbumTypes")
    names = [_type_name(t).lower() for t in (secondary_types or [])] or ["studio"]
    # A type the profile doesn't list at all can't be filtered by it.
    return all(n in secondary or n not in known for n in names)


def _allows_everything(profile: dict, schema: dict) -> bool:
    return all(
        _all_names(schema, key) <= _allowed_names(profile, key)
        for key in ("primaryAlbumTypes", "secondaryAlbumTypes")
    )


def _widen(profile: dict, schema: dict) -> dict:
    """Copy of `profile` with every primary + secondary album type from the
    schema allowed. Release statuses stay exactly as the profile has them
    (usually Official only) — only album types are widened."""
    out = dict(profile)
    for key in ("primaryAlbumTypes", "secondaryAlbumTypes"):
        out[key] = [
            {**item, "allowed": True}
            for item in (schema.get(key) or profile.get(key) or [])
        ]
    if profile is schema or not out.get("releaseStatuses"):
        out["releaseStatuses"] = [
            {**item, "allowed": _type_name(item).lower() == "official"}
            for item in (schema.get("releaseStatuses") or [])
        ]
    return out


async def _metadata_profiles() -> list[dict]:
    async with _client() as c:
        r = await c.get("/metadataprofile")
        r.raise_for_status()
        return r.json()


async def _metadata_profile(profile_id: Optional[int]) -> Optional[dict]:
    for p in await _metadata_profiles():
        if p.get("id") == profile_id:
            return p
    return None


async def ensure_all_types_profile() -> int:
    """Id of a metadata profile allowing every primary + secondary album type
    Lidarr knows (per /metadataprofile/schema). Reuses an existing one, else
    creates "Lidseeker (all types)": a clone of METADATA_PROFILE_ID with all
    album types allowed. Cached for the process lifetime."""
    global _all_types_profile_id
    if _all_types_profile_id is not None:
        return _all_types_profile_id
    async with _client() as c:
        r = await c.get("/metadataprofile/schema")
        r.raise_for_status()
        schema = r.json()
    profiles = await _metadata_profiles()
    # Prefer the configured default if it already allows everything, then our
    # own profile, then any other.
    profiles.sort(key=lambda p: (
        p.get("id") != config.METADATA_PROFILE_ID,
        p.get("name") != ALL_TYPES_PROFILE_NAME,
    ))
    for p in profiles:
        if _allows_everything(p, schema):
            _all_types_profile_id = p["id"]
            return p["id"]
    ours = next((p for p in profiles if p.get("name") == ALL_TYPES_PROFILE_NAME), None)
    async with _client() as c:
        if ours:
            # Ours exists but Lidarr has since gained a type — widen it in place.
            r = await c.put(f"/metadataprofile/{ours['id']}", json=_widen(ours, schema))
            r.raise_for_status()
            _all_types_profile_id = ours["id"]
            return ours["id"]
        base = next((p for p in profiles if p.get("id") == config.METADATA_PROFILE_ID),
                    None) or schema
        new = _widen(base, schema)
        new.pop("id", None)
        new["name"] = ALL_TYPES_PROFILE_NAME
        r = await c.post("/metadataprofile", json=new)
        r.raise_for_status()
        _all_types_profile_id = r.json()["id"]
        return _all_types_profile_id


async def _profile_for_new_artist(album_type: Optional[str],
                                  secondary_types: list) -> Optional[int]:
    """Metadata profile to add a brand-new artist on: None (the configured
    default) when it lets the requested album through, else the all-types one."""
    base = await _metadata_profile(config.METADATA_PROFILE_ID)
    if base is not None and profile_allows(base, album_type, secondary_types):
        return None
    return await ensure_all_types_profile()


async def _put_artist(artist: dict) -> None:
    async with _client() as c:
        r = await c.put(f"/artist/{artist['id']}", json=artist)
        r.raise_for_status()


async def _get_artist(artist_id: int) -> dict:
    async with _client() as c:
        r = await c.get(f"/artist/{artist_id}")
        r.raise_for_status()
        return r.json()


async def _switch_to_all_types(artist_id: int, foreign_album_id: str) -> Optional[dict]:
    """Move an existing artist onto the all-types profile so `foreign_album_id`
    materialises, WITHOUT monitoring anything else. Caller holds the artist lock.

    1. snapshot the artist's album ids + monitorNewItems;
    2. monitorNewItems="none" + switch metadataProfileId (one artist PUT);
    3. blocking RefreshArtist, then look for the album;
    4. unmonitor every album that wasn't in the snapshot except the requested
       one, and restore monitorNewItems — so a monitorNewItems="all" artist
       doesn't suddenly start downloading all of its singles and EPs.
    Returns the album, or None if it still didn't appear."""
    target = await ensure_all_types_profile()
    artist = await _get_artist(artist_id)
    if artist.get("metadataProfileId") == target:
        return None   # already on it — the album is missing for another reason
    before = {a.get("id") for a in await _albums_for_artist_id(artist_id)}
    original_new_items = artist.get("monitorNewItems") or "all"
    artist["monitorNewItems"] = "none"
    artist["metadataProfileId"] = target
    await _put_artist(artist)
    album = None
    try:
        await refresh_artist(artist_id, timeout=300.0)
        album = await _wait_for_album(artist_id, foreign_album_id, tries=5)
    finally:
        extra = [
            a["id"] for a in await _albums_for_artist_id(artist_id)
            if a.get("id") not in before and a.get("foreignAlbumId") != foreign_album_id
        ]
        if extra:
            await set_album_monitored(extra, False)
        if original_new_items != "none":
            fresh = await _get_artist(artist_id)
            fresh["monitorNewItems"] = original_new_items
            await _put_artist(fresh)
    return album


def _missing_reason(profile_blocked: bool, album_type: Optional[str],
                    secondary_types: list) -> str:
    """User-facing reason a requested album never appeared under its artist."""
    if profile_blocked:
        kind = " / ".join(
            [album_type or "album"] + [_type_name(t) for t in secondary_types or []]
        )
        return (
            f"This artist's Lidarr metadata profile doesn't include {kind} "
            "releases, so Lidarr won't list this album. Allow that type in the "
            "profile (or set AUTO_FIX_METADATA_PROFILE=true) and tap Retry."
        )
    return (
        "Couldn't find this album in Lidarr to download — Lidarr doesn't list it "
        "under this artist (often a Various Artists / compilation release filed "
        "under another artist)."
    )


# --------------------------------------------------------------------------
# Editions (which release of an album to download)
# --------------------------------------------------------------------------
# A release group (album) has many releases — Rubber Soul has 119, with 14, 15,
# 26 and 28 tracks. Lidarr downloads whichever release is monitored, so a
# request can end up chasing a 28-track deluxe the user never wanted. Releases
# are grouped into "editions" by (trackCount, mediumCount) so the picker shows a
# handful of human choices instead of 119 pressings.
_EDITIONS_CACHE_MAX = 512
_editions_cache: dict[str, tuple[list[dict], dict[str, str]]] = {}
_MAX_FORMATS = 3
_MAX_COUNTRIES = 4
# Words in release titles / disambiguation worth surfacing as a hint.
_EDITION_HINTS = (
    ("super deluxe", "Super Deluxe"), ("deluxe", "Deluxe"), ("remaster", "Remaster"),
    ("anniversary", "Anniversary"), ("expanded", "Expanded"), ("bonus", "Bonus tracks"),
    ("mono", "Mono"), ("live", "Live"), ("demo", "Demos"),
)


def _norm_format(fmt: Optional[str]) -> list[str]:
    """Lidarr formats look like 'CD', '12" Vinyl', 'Digital Media', '2xCD' or
    'CD, DVD'. Reduce each medium to a short readable name."""
    import re
    out: list[str] = []
    for part in (fmt or "").split(","):
        part = re.sub(r"^\s*\d+\s*x\s*", "", part).strip()
        if not part:
            continue
        low = part.lower()
        if "vinyl" in low:
            name = "Vinyl"
        elif "digital" in low:
            name = "Digital"
        elif "cd" in low.split() or low.endswith("cd"):
            name = "CD"
        elif "cassette" in low:
            name = "Cassette"
        else:
            name = part
        if name not in out:
            out.append(name)
    return out


def _release_date_key(rel: dict) -> str:
    d = rel.get("releaseDate") or ""
    return d[:10] if _year(d) else "9999"


def _format_rank(rel: dict) -> int:
    """Representative-release preference: Digital, then CD, then vinyl/cassette/
    anything else — the formats Soulseek/indexer rips are usually of."""
    fmts = _norm_format(rel.get("format"))
    if "Digital" in fmts:
        return 0
    if "CD" in fmts:
        return 1
    return 2


def _edition_hint(rels: list[dict]) -> Optional[str]:
    text = " ".join(
        f"{r.get('title') or ''} {r.get('disambiguation') or ''}" for r in rels
    ).lower()
    hits: list[str] = []
    for word, label in _EDITION_HINTS:
        if word in text and not any(word in h.lower() for h in hits):
            hits.append(label)
        if len(hits) >= 2:
            break
    if hits:
        return ", ".join(hits)
    # No keyword: show a disambiguation shared by most of the group (e.g. "UK
    # mono"), but not one-off pressing notes.
    dis = Counter((r.get("disambiguation") or "").strip() for r in rels)
    dis.pop("", None)
    if dis:
        top, n = dis.most_common(1)[0]
        if n * 2 >= len(rels):
            return top if len(top) <= 40 else top[:39].rstrip() + "…"
    return None


def edition_label(e: dict) -> str:
    """'14 tracks · CD, Vinyl · 1965', '28 tracks · 2 discs · CD · 2009 · Remaster'."""
    parts = [f"{e['trackCount']} track{'s' if e['trackCount'] != 1 else ''}"]
    if (e.get("mediumCount") or 1) > 1:
        parts.append(f"{e['mediumCount']} discs")
    if e.get("formats"):
        parts.append(", ".join(e["formats"]))
    if e.get("year"):
        parts.append(str(e["year"]))
    if e.get("hint"):
        parts.append(e["hint"])
    return " · ".join(parts)


def edition_short_label(e: dict) -> str:
    """For a request row: '14-track edition' / '28-track edition (Remaster)'."""
    base = f"{e['trackCount']}-track edition"
    return f"{base} ({e['hint']})" if e.get("hint") else base


def group_editions(releases: list[dict]) -> tuple[list[dict], dict[str, str]]:
    """Group an album's releases into editions. Returns (editions, {releaseId:
    edition key}). Bootlegs/promos are ignored when any Official release exists.

    `recommended` marks the "standard edition": the most common track count
    among (official) releases, ties going to the earliest — and of those, the
    group holding the earliest release."""
    rels = [r for r in releases or [] if r.get("foreignReleaseId")]
    official = [r for r in rels if (r.get("status") or "").lower() == "official"]
    pool = official or rels
    if not pool:
        return [], {}

    groups: dict[str, list[dict]] = {}
    for r in sorted(pool, key=_release_date_key):
        key = f"{r.get('trackCount') or 0}x{r.get('mediumCount') or 1}"
        groups.setdefault(key, []).append(r)

    counts = Counter(r.get("trackCount") or 0 for r in pool)
    first_seen = {}
    for r in sorted(pool, key=_release_date_key):
        first_seen.setdefault(r.get("trackCount") or 0, _release_date_key(r))
    top_tc = min(counts, key=lambda tc: (-counts[tc], first_seen[tc]))
    rec_rel = min((r for r in pool if (r.get("trackCount") or 0) == top_tc),
                  key=_release_date_key)
    rec_key = f"{rec_rel.get('trackCount') or 0}x{rec_rel.get('mediumCount') or 1}"

    editions: list[dict] = []
    index: dict[str, str] = {}
    for key, members in groups.items():
        fmt_counts: Counter = Counter()
        country_counts: Counter = Counter()
        for r in members:
            index[r["foreignReleaseId"]] = key
            fmt_counts.update(_norm_format(r.get("format")))
            country_counts.update(c for c in (r.get("country") or []) if c)
        # Digital > CD > other, then the earliest (members are date-sorted).
        rep = min(members, key=_format_rank)
        years = [y for y in (_year(r.get("releaseDate")) for r in members) if y]
        e = {
            "key": key,
            "trackCount": rep.get("trackCount") or 0,
            "mediumCount": rep.get("mediumCount") or 1,
            "formats": [f for f, _ in fmt_counts.most_common(_MAX_FORMATS)],
            "countries": [c for c, _ in country_counts.most_common(_MAX_COUNTRIES)],
            "year": min(years) if years else None,
            "releaseCount": len(members),
            "representativeReleaseId": rep["foreignReleaseId"],
            "recommended": key == rec_key,
            "hint": _edition_hint(members),
        }
        e["label"] = edition_label(e)
        e["shortLabel"] = edition_short_label(e)
        editions.append(e)
    editions.sort(key=lambda e: (not e["recommended"], e["trackCount"], e["mediumCount"]))
    return editions, index


async def album_editions(foreign_album_id: str, info: Optional[dict] = None) -> list[dict]:
    """Editions of an album (release-group MBID), from Lidarr's lookup — works
    before the album is in the library. Cached for the process life."""
    return (await _editions_with_index(foreign_album_id, info))[0]


async def _editions_with_index(foreign_album_id: str,
                               info: Optional[dict] = None) -> tuple[list[dict], dict[str, str]]:
    hit = _editions_cache.get(foreign_album_id)
    if hit is not None:
        return hit
    if info is None:
        info = await lookup_album_by_id(foreign_album_id)
    if not info:
        return [], {}
    result = group_editions(info.get("releases") or [])
    if not result[0]:
        return result   # don't cache an empty answer (lookup may have been partial)
    if len(_editions_cache) >= _EDITIONS_CACHE_MAX:
        del _editions_cache[next(iter(_editions_cache))]
    _editions_cache[foreign_album_id] = result
    return result


async def edition_for_release(foreign_album_id: str, release_foreign_id: str,
                              info: Optional[dict] = None) -> Optional[dict]:
    """The edition a release belongs to, or None if it isn't one of the album's."""
    editions, index = await _editions_with_index(foreign_album_id, info)
    key = index.get(release_foreign_id)
    return next((e for e in editions if e["key"] == key), None) if key else None


def _release_applied(album: dict, release_foreign_id: str, strict: bool = True) -> bool:
    """True when exactly the chosen release is monitored and anyReleaseOk matches
    (false for an explicit choice, true for an auto-applied recommendation)."""
    monitored = [r.get("foreignReleaseId") for r in album.get("releases") or []
                 if r.get("monitored")]
    return monitored == [release_foreign_id] and album.get("anyReleaseOk") is (not strict)


async def set_album_release(album_id: int, release_foreign_id: str,
                            strict: bool = True) -> bool:
    """Make `release_foreign_id` the album's one monitored release. Full-object
    PUT /album/{id}. `strict` (the user explicitly chose this edition) also sets
    anyReleaseOk=false so Lidarr won't switch; an auto-applied recommendation
    keeps anyReleaseOk=true so Lidarr can still match whatever files arrive.
    Returns False when the release isn't on the library album."""
    async with _client() as c:
        r = await c.get(f"/album/{album_id}")   # fresh, not the 3s cache
        r.raise_for_status()
        album = r.json()
        releases = album.get("releases") or []
        if not any(x.get("foreignReleaseId") == release_foreign_id for x in releases):
            return False
        if _release_applied(album, release_foreign_id, strict):
            return True
        for x in releases:
            x["monitored"] = x.get("foreignReleaseId") == release_foreign_id
        album["anyReleaseOk"] = not strict
        r = await c.put(f"/album/{album_id}", json=album)
        r.raise_for_status()
    _album_cache.pop(album_id, None)
    return True


async def _apply_edition(foreign_album_id: str, album_id: int, info: dict,
                         release_foreign_id: Optional[str],
                         strict: bool = True) -> tuple[Optional[str], Optional[str]]:
    """Pin the chosen edition (strict when the user chose it), or the recommended
    one — loosely, anyReleaseOk left true — when none was chosen (bulk requests,
    old clients). An album with a single edition is left on Lidarr's defaults.
    An auto-applied edition is skipped once the album has files: Lidarr may have
    matched them to a sibling release, and re-pinning would unlink them.
    Returns (release id applied, short label) or (None, None)."""
    editions, _ = await _editions_with_index(foreign_album_id, info)
    if release_foreign_id:
        chosen = await edition_for_release(foreign_album_id, release_foreign_id, info)
        target = release_foreign_id
    else:
        if len(editions) <= 1:
            return None, None
        chosen = next((e for e in editions if e["recommended"]), editions[0])
        target = chosen["representativeReleaseId"]
        strict = False
    try:
        if not strict:
            stats = (await _get_album(album_id)).get("statistics") or {}
            if (stats.get("trackFileCount") or 0) > 0:
                return None, None
        if not await set_album_release(album_id, target, strict=strict):
            return None, None
    except httpx.HTTPError:
        # Never fail a request over the edition pin; the reconcile loop
        # re-asserts a chosen edition later.
        return (release_foreign_id, chosen["shortLabel"] if chosen else None) \
            if release_foreign_id else (None, None)
    return target, (chosen["shortLabel"] if chosen else None)


# --------------------------------------------------------------------------
# Request orchestration
# --------------------------------------------------------------------------
async def request_album(foreign_album_id: str,
                        release_foreign_id: Optional[str] = None,
                        explicit: Optional[bool] = None) -> dict:
    """Ensure the album's artist exists, monitor the album, trigger search.
    Returns {lidarr_artist_id, lidarr_album_id, title, artist, imageUrl,
    release_foreign_id, release_label}.

    `release_foreign_id` pins the edition to download — strictly
    (anyReleaseOk=false) when `explicit` (the default when a release is given).
    Without one the recommended edition is applied loosely (unless the album
    has only one edition).

    Never touches albums other than the one requested — safe for artists with
    a large or carefully curated discography."""
    info = await lookup_album_by_id(foreign_album_id)
    if not info:
        raise ValueError("Album not found in Lidarr metadata")
    artist = info.get("artist", {}) or {}
    foreign_artist_id = artist.get("foreignArtistId")
    album_type = info.get("albumType")
    secondary_types = info.get("secondaryTypes") or []

    async with _artist_lock(foreign_artist_id or foreign_album_id):
        existing = await find_library_artist(foreign_artist_id)
        profile_blocked = False
        if existing:
            artist_id = existing["id"]
            # Lidarr only includes albums of *monitored* artists in its
            # wanted/missing list (the pool Soularr reads). If the user had the
            # artist unmonitored (e.g. after carefully curating what to grab),
            # we must flip it ON so the newly-requested album is eligible.
            # set_artist_monitored is a plain PUT — it toggles only the top-level
            # flag; per-album monitoring is left untouched.
            await set_artist_monitored(artist_id, True)
            # An existing artist already has its albums listed, so when the
            # album isn't there and the profile filters its type out, don't
            # sit through the full wait first.
            album = await _wait_for_album(artist_id, foreign_album_id, tries=1)
            if album is None:
                profile = await _metadata_profile(existing.get("metadataProfileId"))
                profile_blocked = (
                    profile is not None
                    and not profile_allows(profile, album_type, secondary_types)
                )
                if profile_blocked and config.AUTO_FIX_METADATA_PROFILE:
                    album = await _switch_to_all_types(artist_id, foreign_album_id)
                    profile_blocked = False
                elif not profile_blocked:
                    album = await _wait_for_album(artist_id, foreign_album_id)
        else:
            profile_id = None
            if config.AUTO_FIX_METADATA_PROFILE:
                profile_id = await _profile_for_new_artist(album_type, secondary_types)
            created = await add_artist(artist, monitor="none", search_missing=False,
                                       metadata_profile_id=profile_id)
            artist_id = created["id"]
            album = await _wait_for_album(artist_id, foreign_album_id)

        album_id = album["id"] if album else None
        applied_release = release_label = None
        if album_id:
            if not await _monitor_album(artist_id, album_id):
                raise RuntimeError(
                    "Couldn't get Lidarr to monitor this album (its tracks never "
                    "loaded). Tap Retry to try again."
                )
            # Pin the edition BEFORE searching so the first grab targets it.
            applied_release, release_label = await _apply_edition(
                foreign_album_id, album_id, info, release_foreign_id,
                strict=bool(release_foreign_id) if explicit is None else explicit,
            )
            if config.TRIGGER_ALBUM_SEARCH:
                await album_search([album_id])

    result = {
        "lidarr_artist_id": artist_id,
        "lidarr_album_id": album_id,
        "title": info.get("title"),
        "artist": artist.get("artistName"),
        "imageUrl": _best_image(info.get("images", []), "album"),
        "release_foreign_id": applied_release,
        "release_label": release_label,
    }
    if not album_id:
        result["missing_reason"] = _missing_reason(profile_blocked, album_type,
                                                   secondary_types)
    return result


async def request_artist(foreign_artist_id: str) -> dict:
    """Add the artist with the whole discography monitored + searched."""
    info = await lookup_artist_by_id(foreign_artist_id)
    if not info:
        raise ValueError("Artist not found in Lidarr metadata")

    existing = await find_library_artist(foreign_artist_id)
    if existing:
        artist_id = existing["id"]
        await set_album_monitored(
            [a["id"] for a in await _albums_for_artist_id(artist_id)], True
        )
    else:
        created = await add_artist(info, monitor="all", search_missing=True)
        artist_id = created["id"]

    return {
        "lidarr_artist_id": artist_id,
        "lidarr_album_id": None,
        "title": info.get("artistName"),
        "artist": None,
        "imageUrl": _best_image(info.get("images", []), "artist"),
    }


# --------------------------------------------------------------------------
# Status (for /requests)
# --------------------------------------------------------------------------
def _status_from_percent(percent: Optional[float]) -> str:
    if not percent:
        return "pending"
    if percent >= 100:
        return "available"
    return "downloading"


async def request_status(lidarr_album_id: Optional[int],
                         lidarr_artist_id: Optional[int]) -> str:
    try:
        if lidarr_album_id:
            stats = await _album_stats(lidarr_album_id)
            return _status_from_percent(stats.get("percentOfTracks"))
        if lidarr_artist_id:
            async with _client() as c:
                r = await c.get(f"/artist/{lidarr_artist_id}")
                r.raise_for_status()
                stats = r.json().get("statistics", {}) or {}
                return _status_from_percent(stats.get("percentOfTracks"))
    except httpx.HTTPError:
        return "pending"
    return "pending"


# --------------------------------------------------------------------------
# Pipeline (detailed progress for the My Requests expand view)
# --------------------------------------------------------------------------
# Ordered stages the app renders as a stepper.
PIPELINE_STAGES = ["requested", "searching", "downloading", "importing", "available"]


# Short-lived cache for /album/{id}. request_status + request_pipeline both read
# the same album in one /api/requests pass, and the list is polled every few
# seconds, so a 3s TTL collapses the duplicate fetches without showing stale data.
_ALBUM_TTL = 3.0
_ALBUM_CACHE_MAX = 512
_album_cache: dict[int, tuple[float, dict]] = {}


async def _get_album(album_id: int) -> dict:
    now = time.monotonic()
    hit = _album_cache.get(album_id)
    if hit and now - hit[0] < _ALBUM_TTL:
        return hit[1]
    async with _client() as c:
        r = await c.get(f"/album/{album_id}")
        r.raise_for_status()
        data = r.json()
    # Bound growth: drop expired entries, then the oldest if still over cap.
    if len(_album_cache) >= _ALBUM_CACHE_MAX:
        for k in [k for k, (ts, _) in _album_cache.items() if now - ts >= _ALBUM_TTL]:
            del _album_cache[k]
        while len(_album_cache) >= _ALBUM_CACHE_MAX:
            del _album_cache[next(iter(_album_cache))]
    _album_cache[album_id] = (now, data)
    return data


async def _album_stats(album_id: int) -> dict:
    return (await _get_album(album_id)).get("statistics", {}) or {}


async def queue_index() -> dict[int, str]:
    """Map albumId -> Lidarr trackedDownloadState for everything in the queue,
    fetched ONCE so callers don't re-pull the whole queue per album. Returns {}
    on any upstream error (callers degrade to a coarse stage)."""
    try:
        async with _client() as c:
            r = await c.get("/queue", params={"pageSize": 100})
            r.raise_for_status()
            idx: dict[int, str] = {}
            for rec in r.json().get("records", []):
                aid = rec.get("albumId")
                if aid is not None:
                    state = rec.get("trackedDownloadState") or rec.get("status")
                    if state:
                        idx[aid] = state
            return idx
    except httpx.HTTPError:
        return {}


# Lidarr's own blocklist: releases it rejected (failed download/import). In
# native mode a blocklisted album with nothing in the queue is stuck until the
# entry is cleared. Fetched once per /api/requests pass and cached briefly.
_BLOCKLIST_PAGE_SIZE = 200
_BLOCKLIST_MAX_PAGES = 50  # hard stop: 10k entries
_BLOCKLIST_TTL = 30.0
_blocklist_cache: Optional[tuple[float, dict[int, list[int]]]] = None
_blocklist_inflight: Optional[asyncio.Task] = None


async def _fetch_blocklist() -> dict[int, list[int]]:
    """Page through GET /blocklist → {albumId: [blocklist entry ids]}.
    Raises httpx.HTTPError on upstream failure."""
    idx: dict[int, list[int]] = {}
    async with _client() as c:
        page = 1
        while page <= _BLOCKLIST_MAX_PAGES:
            r = await c.get("/blocklist", params={
                "page": page, "pageSize": _BLOCKLIST_PAGE_SIZE,
                "sortKey": "date", "sortDirection": "descending",
            })
            r.raise_for_status()
            body = r.json() or {}
            records = body.get("records") or []
            for rec in records:
                bid = rec.get("id")
                if bid is None:
                    continue
                for aid in rec.get("albumIds") or []:
                    idx.setdefault(aid, []).append(bid)
            total = body.get("totalRecords") or 0
            if not records or page * _BLOCKLIST_PAGE_SIZE >= total:
                break
            page += 1
    return idx


async def blocklist_index() -> dict[int, list[int]]:
    """Map albumId -> Lidarr blocklist entry ids, cached for _BLOCKLIST_TTL and
    shared by concurrent callers (one upstream fetch per /api/requests pass).
    Returns {} on any upstream error."""
    global _blocklist_cache, _blocklist_inflight
    now = time.monotonic()
    if _blocklist_cache and now - _blocklist_cache[0] < _BLOCKLIST_TTL:
        return _blocklist_cache[1]
    task = _blocklist_inflight
    if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
        task = _blocklist_inflight = asyncio.ensure_future(_fetch_blocklist())
    try:
        idx = await asyncio.shield(task)
    except httpx.HTTPError:
        return {}
    _blocklist_cache = (time.monotonic(), idx)
    return idx


def invalidate_blocklist_cache() -> None:
    global _blocklist_cache
    _blocklist_cache = None


async def clear_blocklist_for_album(album_id: Optional[int]) -> int:
    """Delete every Lidarr blocklist entry for this album so it can be grabbed
    again. Returns how many were cleared (0 = nothing to clear, no DELETE sent).
    Raises httpx.HTTPError if Lidarr can't be reached."""
    if not album_id:
        return 0
    ids = (await _fetch_blocklist()).get(album_id, [])
    if ids:
        async with _client() as c:
            r = await c.request("DELETE", "/blocklist/bulk", json={"ids": ids})
            r.raise_for_status()
    invalidate_blocklist_cache()
    return len(ids)


async def _queue_state_for_album(album_id: int) -> Optional[str]:
    """Single-album fallback used when no pre-fetched queue index is supplied."""
    return (await queue_index()).get(album_id)


def _build_pipeline(stage: str, percent: float, files: int, total: int,
                    detail: str, failed: bool = False, stuck: bool = False) -> dict:
    return {
        "stage": stage,
        "stageIndex": PIPELINE_STAGES.index(stage) if stage in PIPELINE_STAGES else 0,
        "stages": PIPELINE_STAGES,
        "percent": round(percent or 0, 1),
        "trackFiles": files,
        "trackCount": total,
        "detail": detail,
        "failed": failed,
        "stuck": stuck,
    }


# A request still "searching" after this long with no progress is flagged stuck.
_STUCK_AFTER_SECONDS = 25 * 60


def _is_stuck(created_at: Optional[str]) -> bool:
    if not created_at:
        return False
    from datetime import datetime, timezone
    try:
        started = datetime.fromisoformat(created_at)
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - started).total_seconds() > _STUCK_AFTER_SECONDS
    except ValueError:
        return False


async def request_pipeline(lidarr_album_id: Optional[int],
                           lidarr_artist_id: Optional[int],
                           artist_name: Optional[str],
                           status: str,
                           created_at: Optional[str] = None,
                           queue_index: Optional[dict[int, str]] = None) -> dict:
    """Resolve where a request sits in the pipeline:
    requested -> searching -> downloading -> importing -> available.
    Best-effort: any upstream hiccup degrades gracefully to a coarse stage.

    Pass `queue_index` (from `queue_index()`) when resolving many requests at once
    so the Lidarr queue is fetched once for the whole batch, not once per album."""
    from . import slskd, soularr_cfg  # local import to avoid a cycle at module load

    if status == "error":
        return _build_pipeline("requested", 0, 0, 0,
                               "Request failed — tap Retry.", failed=True)
    if status == "failed":
        return _build_pipeline(
            "searching", 0, 0, 0,
            f"No source found after {config.SEARCH_GIVE_UP_ATTEMPTS} searches — tap Retry.",
            failed=True,
        )
    if not lidarr_album_id:
        return _build_pipeline("requested", 0, 0, 0, "Adding to Lidarr…")

    try:
        stats = await _album_stats(lidarr_album_id)
    except httpx.HTTPError:
        stats = {}
    pct = stats.get("percentOfTracks") or 0
    files = stats.get("trackFileCount") or 0
    total = stats.get("trackCount") or 0

    if pct >= 100:
        return _build_pipeline("available", 100, files, total,
                               f"In your library — {files}/{total} tracks.")

    # Live download view from slskd (the phase Lidarr's own queue can't see,
    # because Soularr downloads via slskd before handing off to Lidarr).
    prog = await slskd.artist_progress(artist_name)
    if prog and prog["active"]:
        return _build_pipeline(
            "downloading", pct, files, total,
            f"Downloading from slskd — {prog['files_done']}/{prog['files_total']} "
            f"files ({prog['percent']}%)"
            + (f" from {prog['username']}" if prog.get("username") else ""),
        )

    # Lidarr-tracked phase (import after slskd completes). Use the batch-fetched
    # queue index when one was supplied, else fall back to a single-album lookup.
    if queue_index is not None:
        qstate = queue_index.get(lidarr_album_id)
    else:
        try:
            qstate = await _queue_state_for_album(lidarr_album_id)
        except httpx.HTTPError:
            qstate = None
    if qstate:
        q = qstate.lower()
        if "import" in q:
            return _build_pipeline("importing", pct, files, total,
                                   "Importing into your library…")
        return _build_pipeline("downloading", pct, files, total,
                               "Downloading…")

    if 0 < files < total:
        return _build_pipeline("importing", pct, files, total,
                               f"Imported {files}/{total} tracks — finishing up.")

    # A failed import got the album denylisted by Soularr → needs a retry.
    if soularr_cfg.is_denylisted(lidarr_album_id):
        return _build_pipeline("searching", pct, files, total,
                               "A download failed to import — tap Retry.", failed=True)

    # Native mode: Lidarr itself rejected the release (blocklisted it) and has
    # nothing else in flight → stuck until a retry clears the entry.
    if not config.SOULARR_ENABLED and (await blocklist_index()).get(lidarr_album_id):
        return _build_pipeline("searching", pct, files, total,
                               "A download was rejected — tap Retry.", failed=True)

    # Monitored + missing, nothing in flight: Soularr is/Will be searching slskd.
    if _is_stuck(created_at):
        return _build_pipeline(
            "searching", pct, files, total,
            "Still looking — no source found yet. Tap Retry to search again.",
            stuck=True,
        )
    return _build_pipeline("searching", pct, files, total,
                           "Searching Soulseek for a source…")
