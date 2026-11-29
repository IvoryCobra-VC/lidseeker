"""Playlist import: turn a Spotify / ListenBrainz link, pasted "Artist - Track"
lines or a CSV export into the set of unique albums to request.

Lidarr is album-centric, so every imported track is mapped to its parent
release-group (= Lidarr foreignAlbumId) and the playlist collapses to unique
albums with a "N tracks from this playlist" count.

Flow: `parse_source()` → list of items ({artist, track?, album?, mbid?, isrc?,
line}) → `resolve()` → {albums, unmatched}. Resolving a long playlist takes a
while (MusicBrainz allows ~1 req/s), so the API runs it as a background job
(`start_job` / `get_job`) the client polls.
"""
import asyncio
import base64
import csv
import io
import logging
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from . import config, db, lidarr

log = logging.getLogger("lidseeker")

# Longest playlist one import will resolve.
MAX_TRACKS = 500
# Biggest pasted text / CSV body accepted (characters).
MAX_TEXT_CHARS = 200_000


# User-facing messages for import problems, keyed by code. Clients only ever see
# these fixed strings — never an exception's own text.
MESSAGES = {
    "unsupported_link": "That link isn't supported — paste a Spotify or ListenBrainz playlist "
                        "link, or a list of \"Artist - Track\" lines.",
    "csv_header": "That CSV needs a header row with an artist column and a track or album column.",
    "spotify_auth": "Spotify rejected the configured client ID / secret.",
    "spotify_off": "Spotify import isn't set up on this server "
                   "(SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET).",
    "spotify_404": "Spotify couldn't find that link. Private playlists and Spotify-made "
                   "(editorial / \"Made for you\") playlists can't be read by apps — copy it "
                   "into your own public playlist first.",
    "lb_404": "ListenBrainz couldn't find that playlist (is it public?).",
    "empty": "Paste a playlist link or some \"Artist - Track\" lines.",
    "too_long": "That's too much text — split it into smaller imports.",
    "no_tracks": "Couldn't find any tracks in that.",
}
GENERIC_ERROR = "Import failed."


class ImportSourceError(ValueError):
    """A user-facing problem with the import source (bad link, private playlist…).
    `code` is a key of MESSAGES."""

    def __init__(self, code: str) -> None:
        super().__init__(MESSAGES.get(code, GENERIC_ERROR))
        self.code = code


# --------------------------------------------------------------------------
# HTTP + MusicBrainz rate limiting
# --------------------------------------------------------------------------
# Tests swap this for an httpx.MockTransport so nothing real is ever called.
_transport: Optional[httpx.AsyncBaseTransport] = None


def _http(**kw) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=20.0, transport=_transport, **kw)


class _Throttle:
    """At most one call per `interval` seconds across the whole process."""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def wait(self) -> None:
        async with self._lock:
            delay = self._last + self.interval - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._last = time.monotonic()


# MusicBrainz asks for ≤1 request/second per client. A playlist import is the
# one place we fire many lookups back to back, so they all go through this.
mb_throttle = _Throttle(1.0)


async def _mb_search_tracks(query: str, limit: int = 5) -> list[dict]:
    await mb_throttle.wait()
    return await lidarr.search_tracks(query, limit=limit)


# A popular song has hundreds of recordings (live bootlegs, compilations…)
# that MusicBrainz scores identically, so the studio take is rarely in the
# first page. Ask for official studio-album appearances first.
_STUDIO_FILTER = " AND status:official AND primarytype:album"


# --------------------------------------------------------------------------
# Source detection
# --------------------------------------------------------------------------
_SPOTIFY_URL = re.compile(
    r"^https?://open\.spotify\.com/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?(?:embed/)?"
    r"(playlist|album|track)/([A-Za-z0-9]{10,40})",
    re.I,
)
_SPOTIFY_URI = re.compile(r"^spotify:(playlist|album|track):([A-Za-z0-9]{10,40})$", re.I)
_LB_URL = re.compile(
    r"^https?://(?:www\.|beta\.)?listenbrainz\.org/playlist/([0-9a-f-]{36})", re.I
)
_SPOTIFY_ID = re.compile(r"[A-Za-z0-9]{10,40}")
_MBID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def detect_source(text: str) -> dict:
    """{"kind": "spotify", "type": playlist|album|track, "id"} |
    {"kind": "listenbrainz", "id"} | {"kind": "csv"} | {"kind": "text"}."""
    s = (text or "").strip()
    if "\n" not in s:
        m = _SPOTIFY_URL.match(s) or _SPOTIFY_URI.match(s)
        if m:
            return {"kind": "spotify", "type": m.group(1).lower(), "id": m.group(2)}
        m = _LB_URL.match(s)
        if m:
            return {"kind": "listenbrainz", "id": m.group(1).lower()}
        if re.match(r"^https?://", s, re.I):
            raise ImportSourceError("unsupported_link")
    if _csv_columns(s.split("\n", 1)[0]) is not None:
        return {"kind": "csv"}
    return {"kind": "text"}


# --------------------------------------------------------------------------
# Pasted text
# --------------------------------------------------------------------------
# "Artist - Title", with a hyphen / en dash / em dash surrounded by spaces (so
# hyphenated names like "Jay-Z" stay whole). Also "Title by Artist".
_WS = re.compile(r"\s+")
_DASH_SPLIT = re.compile(r" [-\u2013\u2014] ")
_LEADING_NUM = re.compile(r"^\s*(?:\d{1,4}[.)]\s*|[-*•]\s+)")


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().strip("\"'")).strip()


def parse_text(text: str) -> tuple[list[dict], list[str]]:
    """Parse pasted lines → (items, junk lines). Each item is
    {"artist", "title", "line"}: the title may be a track or an album."""
    items: list[dict] = []
    junk: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        body = _WS.sub(" ", _LEADING_NUM.sub("", line)).strip()
        parts = _DASH_SPLIT.split(body, maxsplit=1)
        if len(parts) == 2:
            artist, title = _clean(parts[0]), _clean(parts[1])
        else:
            # "Title by Artist" — split on the LAST " by " ("Stand by Me by Ben E. King").
            at = body.lower().rfind(" by ")
            if at <= 0:
                junk.append(line)
                continue
            title, artist = _clean(body[:at]), _clean(body[at + 4:])
        if not artist or not title:
            junk.append(line)
            continue
        items.append({"artist": artist, "title": title, "line": line})
    return items, junk


# --------------------------------------------------------------------------
# CSV (incl. Exportify)
# --------------------------------------------------------------------------
_ARTIST_COLS = ("artist name(s)", "artist name", "artist names", "artists", "artist")
_TRACK_COLS = ("track name", "track", "title", "song", "song name", "name")
_ALBUM_COLS = ("album name", "album", "album title", "release")
_ISRC_COLS = ("isrc",)


def _pick(header: list[str], names: tuple[str, ...]) -> Optional[int]:
    low = [h.strip().strip("﻿").lower() for h in header]
    for n in names:
        if n in low:
            return low.index(n)
    return None


def _csv_columns(first_line: str) -> Optional[dict]:
    """Column indexes if `first_line` is a CSV header with an artist column plus a
    track or album column, else None."""
    if "," not in first_line and "\t" not in first_line and ";" not in first_line:
        return None
    try:
        dialect = csv.Sniffer().sniff(first_line, delimiters=",\t;")
        header = next(csv.reader([first_line], dialect))
    except (csv.Error, StopIteration):
        header = next(csv.reader([first_line]))
    a = _pick(header, _ARTIST_COLS)
    t = _pick(header, _TRACK_COLS)
    al = _pick(header, _ALBUM_COLS)
    if a is None or (t is None and al is None):
        return None
    return {"artist": a, "track": t, "album": al, "isrc": _pick(header, _ISRC_COLS)}


def parse_csv(text: str) -> tuple[list[dict], list[str]]:
    """Parse a CSV with a header row (Exportify: "Track Name", "Artist Name(s)",
    "Album Name", "ISRC") → (items, junk rows)."""
    text = (text or "").lstrip("﻿")
    first = text.split("\n", 1)[0]
    cols = _csv_columns(first)
    if cols is None:
        raise ImportSourceError("csv_header")
    try:
        dialect = csv.Sniffer().sniff(first, delimiters=",\t;")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))[1:]
    items: list[dict] = []
    junk: list[str] = []

    def cell(row: list[str], idx: Optional[int]) -> str:
        return _clean(row[idx]) if idx is not None and idx < len(row) else ""

    for row in rows:
        if not any(c.strip() for c in row):
            continue
        # Exportify joins multiple artists with commas inside the cell; the
        # first is the main credit.
        artist = cell(row, cols["artist"]).split(",")[0].strip()
        track = cell(row, cols["track"])
        album = cell(row, cols["album"])
        if not artist or not (track or album):
            junk.append(",".join(row))
            continue
        item: dict[str, Any] = {"artist": artist,
                                "line": f"{artist} - {track or album}"}
        if track:
            item["track"] = track
        if album:
            item["album"] = album
        isrc = cell(row, cols["isrc"])
        if isrc:
            item["isrc"] = isrc.upper()
        items.append(item)
    return items, junk


# --------------------------------------------------------------------------
# Spotify (client-credentials)
# --------------------------------------------------------------------------
_SPOTIFY_API = "https://api.spotify.com/v1"
_SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
_spotify_token: dict[str, Any] = {"token": None, "expires": 0.0}


def spotify_enabled() -> bool:
    return bool(config.SPOTIFY_CLIENT_ID and config.SPOTIFY_CLIENT_SECRET)


async def _spotify_access_token(c: httpx.AsyncClient) -> str:
    if _spotify_token["token"] and time.monotonic() < _spotify_token["expires"]:
        return _spotify_token["token"]
    basic = base64.b64encode(
        f"{config.SPOTIFY_CLIENT_ID}:{config.SPOTIFY_CLIENT_SECRET}".encode()
    ).decode()
    r = await c.post(_SPOTIFY_TOKEN_URL, data={"grant_type": "client_credentials"},
                     headers={"Authorization": f"Basic {basic}"})
    if r.status_code in (400, 401):
        raise ImportSourceError("spotify_auth")
    r.raise_for_status()
    body = r.json()
    _spotify_token["token"] = body["access_token"]
    # Refresh a minute early.
    _spotify_token["expires"] = time.monotonic() + max(60, int(body.get("expires_in", 3600)) - 60)
    return _spotify_token["token"]


def _spotify_item(track: dict) -> Optional[dict]:
    if not track or track.get("type", "track") != "track" or track.get("is_local"):
        return None
    artists = track.get("artists") or []
    artist = (artists[0].get("name") if artists else "") or ""
    name = track.get("name") or ""
    if not artist or not name:
        return None
    album = track.get("album") or {}
    item: dict[str, Any] = {"artist": artist, "track": name, "line": f"{artist} - {name}"}
    if album.get("name"):
        item["album"] = album["name"]
        album_artists = album.get("artists") or []
        if album_artists and album_artists[0].get("name"):
            item["albumArtist"] = album_artists[0]["name"]
    isrc = (track.get("external_ids") or {}).get("isrc")
    if isrc:
        item["isrc"] = isrc.upper()
    return item


async def fetch_spotify(kind: str, sid: str) -> tuple[str, list[dict], int]:
    """(title, items, total tracks in the source). Follows playlist pagination
    up to MAX_TRACKS."""
    if not spotify_enabled():
        raise ImportSourceError("spotify_off")
    if kind not in ("playlist", "album", "track") or not _SPOTIFY_ID.fullmatch(sid or ""):
        raise ImportSourceError("unsupported_link")
    async with _http() as c:
        token = await _spotify_access_token(c)
        h = {"Authorization": f"Bearer {token}"}

        async def get(url: str, **params) -> dict:
            r = await c.get(url, headers=h, params=params or None)
            if r.status_code == 404:
                raise ImportSourceError("spotify_404")
            r.raise_for_status()
            return r.json()

        if kind == "track":
            t = await get(f"{_SPOTIFY_API}/tracks/{sid}")
            item = _spotify_item(t)
            return (t.get("name") or "Spotify track", [item] if item else [], 1)

        if kind == "album":
            a = await get(f"{_SPOTIFY_API}/albums/{sid}")
            artists = a.get("artists") or []
            artist = artists[0].get("name") if artists else ""
            total = (a.get("tracks") or {}).get("total") or 1
            item = {"artist": artist, "album": a.get("name") or "",
                    "line": f"{artist} - {a.get('name')}", "tracks": total}
            upc = (a.get("external_ids") or {}).get("upc")
            if upc:
                item["upc"] = upc
            return (a.get("name") or "Spotify album", [item] if artist else [], total)

        meta = await get(f"{_SPOTIFY_API}/playlists/{sid}", fields="name,tracks.total")
        title = meta.get("name") or "Spotify playlist"
        total = (meta.get("tracks") or {}).get("total") or 0
        items: list[dict] = []
        url: Optional[str] = f"{_SPOTIFY_API}/playlists/{sid}/tracks"
        params: dict[str, Any] = {"limit": 100, "offset": 0, "additional_types": "track"}
        while url and len(items) < MAX_TRACKS:
            page = await get(url, **params)
            for entry in page.get("items") or []:
                it = _spotify_item((entry or {}).get("track") or {})
                if it:
                    items.append(it)
            url = page.get("next")
            params = {}      # `next` already carries the query string
            total = max(total, page.get("total") or 0)
        return title, items[:MAX_TRACKS], total


# --------------------------------------------------------------------------
# ListenBrainz (JSPF)
# --------------------------------------------------------------------------
_LB_API = "https://api.listenbrainz.org/1"


def _lb_recording_mbid(identifier: Any) -> Optional[str]:
    ids = identifier if isinstance(identifier, list) else [identifier]
    for ident in ids:
        if isinstance(ident, str) and "musicbrainz.org/recording/" in ident:
            m = _MBID.search(ident)
            if m:
                return m.group(0).lower()
    return None


def parse_jspf(data: dict) -> tuple[str, list[dict]]:
    pl = (data or {}).get("playlist") or {}
    items: list[dict] = []
    for t in pl.get("track") or []:
        artist = _clean(t.get("creator") or "")
        title = _clean(t.get("title") or "")
        mbid = _lb_recording_mbid(t.get("identifier"))
        if not (mbid or (artist and title)):
            continue
        item: dict[str, Any] = {"artist": artist, "track": title,
                                "line": f"{artist} - {title}" if artist else title}
        if mbid:
            item["mbid"] = mbid
        if t.get("album"):
            item["album"] = _clean(t["album"])
        items.append(item)
    return pl.get("title") or "ListenBrainz playlist", items


async def fetch_listenbrainz(mbid: str) -> tuple[str, list[dict], int]:
    if not _MBID.fullmatch(mbid or ""):
        raise ImportSourceError("unsupported_link")
    mbid = str(uuid.UUID(mbid))
    async with _http(headers={"User-Agent": config.MUSICBRAINZ_USER_AGENT}) as c:
        r = await c.get(f"{_LB_API}/playlist/{mbid}")
        if r.status_code in (401, 403, 404):
            raise ImportSourceError("lb_404")
        r.raise_for_status()
        title, items = parse_jspf(r.json())
    return title, items[:MAX_TRACKS], len(items)


# --------------------------------------------------------------------------
# Parse any source
# --------------------------------------------------------------------------
async def parse_source(text: str) -> dict:
    """{"title", "source", "sourceUrl", "items", "junk", "totalTracks"}."""
    text = (text or "").strip()
    if not text:
        raise ImportSourceError("empty")
    if len(text) > MAX_TEXT_CHARS:
        raise ImportSourceError("too_long")
    src = detect_source(text)
    junk: list[str] = []
    url = None
    if src["kind"] == "spotify":
        title, items, total = await fetch_spotify(src["type"], src["id"])
        url = f"https://open.spotify.com/{src['type']}/{src['id']}"
    elif src["kind"] == "listenbrainz":
        title, items, total = await fetch_listenbrainz(src["id"])
        url = f"https://listenbrainz.org/playlist/{src['id']}/"
    elif src["kind"] == "csv":
        items, junk = parse_csv(text)
        title, total = "Imported CSV", len(items)
    else:
        items, junk = parse_text(text)
        title, total = "Pasted list", len(items)
    if not items and not junk:
        raise ImportSourceError("no_tracks")
    return {"title": title, "source": src["kind"], "sourceUrl": url,
            "items": items[:MAX_TRACKS], "junk": junk, "totalTracks": total}


# --------------------------------------------------------------------------
# Resolve items → albums
# --------------------------------------------------------------------------
_EDITION_SUFFIX = re.compile(
    r"\s*[\(\[][^\)\]]*(remaster|deluxe|edition|expanded|anniversary|version|"
    r"bonus|mono|stereo|explicit|clean)[^\)\]]*[\)\]]\s*$"
    r"|\s+-\s+.*(remaster|deluxe|edition|expanded|anniversary|version).*$",
    re.I,
)


def _base_title(s: Optional[str]) -> str:
    """Normalised title with edition noise ("(Remastered 2011)", "- Deluxe") removed."""
    s = s or ""
    for _ in range(3):
        new = _EDITION_SUFFIX.sub("", s)
        if new == s:
            break
        s = new
    return lidarr._norm_text(s)


def _artist_match(a: Optional[str], b: Optional[str]) -> bool:
    na, nb = lidarr._norm_text(a), lidarr._norm_text(b)
    if not na or not nb:
        return False
    return na == nb or (len(min(na, nb, key=len)) >= 4 and (na in nb or nb in na))


def _lucene(s: str) -> str:
    return re.sub(r'["\\]', " ", s).strip()


class _Resolver:
    def __init__(self) -> None:
        self._album_cache: dict[tuple[str, str], Optional[dict]] = {}
        self._album_locks: dict[tuple[str, str], asyncio.Lock] = {}

    async def album(self, artist: str, title: str) -> Optional[dict]:
        """Exact album match via Lidarr's album search (cached per artist+title,
        so a playlist with 10 tracks off one record costs one lookup)."""
        key = (lidarr._norm_text(artist), _base_title(title))
        if not key[0] or not key[1]:
            return None
        lock = self._album_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key in self._album_cache:
                return self._album_cache[key]
            found = None
            try:
                results = await lidarr.search(f"{artist} {title}", "album")
            except (httpx.HTTPError, ValueError):
                results = []
            for r in results:
                if (r.get("type") == "album" and _base_title(r.get("title")) == key[1]
                        and _artist_match(r.get("artist"), artist)):
                    found = r
                    break
            self._album_cache[key] = found
            return found

    async def track(self, artist: str, title: str) -> Optional[dict]:
        q = f'recording:"{_lucene(title)}"'
        if artist:
            q += f' AND artist:"{_lucene(artist)}"'
        want = _base_title(title)

        def best(results: list[dict]) -> Optional[dict]:
            if artist:
                results = [r for r in results if _artist_match(r.get("artist"), artist)]
            # Prefer the song itself over "Title (Live)" / "(Remix)" variants.
            exact = [r for r in results if _base_title(r.get("title")) == want]
            pool = exact or results
            return pool[0] if pool else None

        # Studio-album appearances first; songs only ever released as a single
        # (or on a soundtrack) fall back to the unfiltered search.
        return (best(await _mb_search_tracks(q + _STUDIO_FILTER, limit=100))
                or best(await _mb_search_tracks(q)))

    async def by_query(self, query: str) -> Optional[dict]:
        results = await _mb_search_tracks(query)
        return results[0] if results else None

    async def resolve_item(self, item: dict) -> Optional[dict]:
        """→ an album SearchResult dict, or None if unmatched."""
        artist = item.get("artist") or ""
        album_artist = item.get("albumArtist") or artist
        # 1. Known album name (Spotify / CSV / JSPF) → exact album match.
        if item.get("album"):
            hit = await self.album(album_artist, item["album"])
            if not hit and album_artist != artist:
                hit = await self.album(artist, item["album"])
            if hit:
                return hit
        # 2. Exact identifiers → MusicBrainz recording → release group.
        if item.get("mbid"):
            tr = await self.by_query(f"rid:{item['mbid']}")
            if tr:
                return _album_from_track(tr)
        if item.get("isrc"):
            tr = await self.by_query(f"isrc:{item['isrc']}")
            if tr:
                return _album_from_track(tr)
        # 3. Pasted "Artist - Title": the title may be an album or a song. An
        #    album/EP match wins outright, but most songs also exist as their
        #    own single ("Karma Police"), and a playlist line means the song —
        #    so for a Single try the song route first (it prefers the studio
        #    album) and only fall back to the single if that finds nothing.
        single = None
        if item.get("title"):
            hit = await self.album(artist, item["title"])
            if hit and hit.get("albumType") == "Single":
                single = hit
            elif hit:
                return hit
        track = item.get("track") or item.get("title")
        if track:
            tr = await self.track(artist, track)
            if tr:
                return _album_from_track(tr)
        return single


def _album_from_track(tr: dict) -> Optional[dict]:
    fid = tr.get("albumForeignId")
    if not fid:
        return None
    return {
        "type": "album",
        "foreignId": fid,
        "title": tr.get("albumTitle") or tr.get("title"),
        "artist": tr.get("artist"),
        "year": tr.get("year"),
        "albumType": tr.get("albumType"),
        "imageUrl": tr.get("imageUrl"),
        "inLibrary": False,
        "requested": bool(tr.get("requested")),
    }


async def _owned_album_ids() -> Optional[set[str]]:
    """foreignAlbumIds the library actually has files for (one Lidarr call), or
    None when Lidarr can't be reached (then the per-result flags stand)."""
    try:
        async with lidarr._client() as c:
            r = await c.get("/album")
            r.raise_for_status()
            return {
                a.get("foreignAlbumId") for a in r.json()
                if ((a.get("statistics") or {}).get("trackFileCount") or 0) > 0
            }
    except (httpx.HTTPError, ValueError):
        return None


# Items resolved at once. MusicBrainz calls are serialised by mb_throttle anyway;
# this lets the (local, fast) Lidarr album lookups overlap with them.
_RESOLVE_CONCURRENCY = 4


async def resolve(items: list[dict], progress=None) -> dict:
    """{"albums": [album + tracksMatched + trackTitles], "unmatched": [line]}.
    `progress(done, total)` is called as items finish."""
    resolver = _Resolver()
    sem = asyncio.Semaphore(_RESOLVE_CONCURRENCY)
    results: list[Optional[dict]] = [None] * len(items)
    done = 0

    async def one(i: int, item: dict) -> None:
        nonlocal done
        async with sem:
            try:
                results[i] = await resolver.resolve_item(item)
            except Exception:  # noqa: BLE001 — one bad line mustn't sink the import
                log.exception("import: resolving %r failed", item.get("line"))
                results[i] = None
            done += 1
            if progress:
                progress(done, len(items))

    await asyncio.gather(*(one(i, it) for i, it in enumerate(items)))

    albums: dict[str, dict] = {}
    unmatched: list[str] = []
    for item, album in zip(items, results, strict=True):
        if not album or not album.get("foreignId"):
            unmatched.append(item.get("line") or "")
            continue
        fid = album["foreignId"]
        entry = albums.get(fid)
        if entry is None:
            entry = albums[fid] = {**album, "tracksMatched": 0, "trackTitles": []}
        n = int(item.get("tracks") or 1)
        entry["tracksMatched"] += n
        name = item.get("track") or item.get("title")
        if name and name not in entry["trackTitles"] and len(entry["trackTitles"]) < 50:
            entry["trackTitles"].append(name)

    out = list(albums.values())
    if out:
        owned = await _owned_album_ids()
        active = db.active_request_foreign_ids()
        for a in out:
            if owned is not None:
                a["inLibrary"] = a["foreignId"] in owned
            a["requested"] = a["foreignId"] in active
    # Most-represented albums first, then keep playlist order.
    order = {a["foreignId"]: i for i, a in enumerate(out)}
    out.sort(key=lambda a: (-a["tracksMatched"], order[a["foreignId"]]))
    return {"albums": out, "unmatched": unmatched}


# --------------------------------------------------------------------------
# Jobs (in-memory, per user, with a TTL)
# --------------------------------------------------------------------------
JOB_TTL_SECONDS = 30 * 60
MAX_RUNNING_PER_USER = 2


@dataclass
class Job:
    id: str
    user_id: int
    created: float
    state: str = "running"           # running | done | error
    done: int = 0
    total: int = 0
    result: Optional[dict] = None
    error: Optional[str] = None
    confirmed: bool = False
    task: Optional[asyncio.Task] = field(default=None, repr=False)

    def view(self) -> dict:
        return {"jobId": self.id, "state": self.state,
                "progress": {"done": self.done, "total": self.total},
                "result": self.result, "error": self.error}


_jobs: dict[str, Job] = {}


def _purge() -> None:
    cutoff = time.monotonic() - JOB_TTL_SECONDS
    for jid in [j for j, job in _jobs.items() if job.created < cutoff]:
        job = _jobs.pop(jid)
        if job.task and not job.task.done():
            job.task.cancel()


class TooManyJobs(Exception):
    pass


def start_job(user_id: int, text: str) -> Job:
    _purge()
    running = sum(1 for j in _jobs.values() if j.user_id == user_id and j.state == "running")
    if running >= MAX_RUNNING_PER_USER:
        raise TooManyJobs()
    job = Job(id=secrets.token_urlsafe(12), user_id=user_id, created=time.monotonic())
    _jobs[job.id] = job
    job.task = asyncio.create_task(_run(job, text))
    return job


async def _run(job: Job, text: str) -> None:
    try:
        parsed = await parse_source(text)
        items = parsed["items"]
        job.total = len(items)

        def progress(done: int, total: int) -> None:
            job.done, job.total = done, total

        res = await resolve(items, progress)
        notice = None
        if parsed["totalTracks"] > len(items) and len(items) >= MAX_TRACKS:
            notice = (f"Only the first {MAX_TRACKS} of {parsed['totalTracks']} tracks "
                      "were imported.")
        job.result = {
            "title": parsed["title"],
            "source": parsed["source"],
            "sourceUrl": parsed["sourceUrl"],
            "totalTracks": len(items),
            "albums": res["albums"],
            "unmatched": res["unmatched"] + parsed["junk"],
            "notice": notice,
        }
        job.state = "done"
    except ImportSourceError as e:
        job.state, job.error = "error", MESSAGES.get(e.code, GENERIC_ERROR)
    except asyncio.CancelledError:
        job.state, job.error = "error", "Import cancelled."
        raise
    except Exception as e:  # noqa: BLE001 — surfaced to the polling client
        log.exception("import job %s failed", job.id)
        job.state = "error"
        job.error = ("Couldn't reach the playlist service — try again in a minute."
                     if isinstance(e, httpx.HTTPError) else "Import failed.")


def get_job(job_id: str, user_id: int) -> Optional[Job]:
    """The job if it exists AND belongs to `user_id` (otherwise None — another
    user's job id is indistinguishable from a missing one)."""
    _purge()
    job = _jobs.get(job_id)
    if not job or job.user_id != user_id:
        return None
    return job
