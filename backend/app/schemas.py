"""Pydantic models for the lidseeker API."""
from typing import Literal, Optional

from pydantic import BaseModel, field_serializer

from . import images


class LoginIn(BaseModel):
    username: str
    password: str


class TokenOut(BaseModel):
    token: str


class _ProxiedImage(BaseModel):
    """Serialises `imageUrl` as a small cached thumbnail (see app/images.py)."""

    @field_serializer("imageUrl", check_fields=False)
    def _thumb(self, v: Optional[str]) -> Optional[str]:
        return images.proxied(v)


class SearchResult(_ProxiedImage):
    type: Literal["artist", "album", "track"]
    foreignId: str                  # artist/album MBID, or recording MBID for tracks
    title: str                      # artist name, album title, or track title
    artist: Optional[str] = None    # for albums/tracks: the artist name
    year: Optional[int] = None
    albumType: Optional[str] = None
    imageUrl: Optional[str] = None
    inLibrary: bool = False
    requested: bool = False         # already has a live request (lock in UI)
    # Track-only: the parent album, so requesting a song can add its album.
    albumForeignId: Optional[str] = None
    albumTitle: Optional[str] = None
    # Album-only: the artist's MBID, so clients can open the artist page.
    artistForeignId: Optional[str] = None


class Recommendation(BaseModel):
    artist: SearchResult            # type 'artist', foreignId = MBID
    because: list[str] = []         # up to 3 library artists that led here
    score: float = 0.0


class Recommendations(BaseModel):
    enabled: bool = True            # false when RECOMMENDATIONS_ENABLED=false
    building: bool = False          # first build still running — show a spinner
    items: list[Recommendation] = []
    updatedAt: Optional[str] = None


class RequestIn(BaseModel):
    type: Literal["artist", "album", "track"]
    foreignId: str
    # Track-only: which release the song belongs to. A track request currently
    # adds this whole album (the proven album pipeline). `mode` is reserved for
    # the upcoming single-track path; for now any track request is album-scoped.
    albumForeignId: Optional[str] = None
    mode: Optional[Literal["album", "track"]] = None
    # Album/track: the edition (release MBID) to download, from
    # /api/album/{id}/editions. Omitted → the recommended edition.
    releaseForeignId: Optional[str] = None


class Edition(BaseModel):
    """One edition of an album: its releases grouped by track + disc count."""
    key: str                         # "<trackCount>x<mediumCount>"
    trackCount: int
    mediumCount: int = 1
    formats: list[str] = []          # most common first, capped
    countries: list[str] = []        # most common first, capped
    year: Optional[int] = None       # earliest release in the group
    releaseCount: int
    representativeReleaseId: str     # pass this as releaseForeignId
    recommended: bool = False        # the standard edition
    hint: Optional[str] = None       # "Remaster", "Deluxe", a disambiguation…
    label: str                       # "14 tracks · CD, Vinyl · 1965"
    shortLabel: str                  # "14-track edition"


class EditionIn(BaseModel):
    releaseForeignId: str


class Pipeline(BaseModel):
    stage: str                    # requested | searching | downloading | importing | available
    stageIndex: int               # position in `stages`
    stages: list[str]             # ordered stage keys for the stepper UI
    percent: float                # overall album completion (percentOfTracks)
    trackFiles: int               # imported track files
    trackCount: int               # total tracks expected
    detail: str                   # human-readable current-stage line
    failed: bool = False          # a download/import failed — needs retry
    stuck: bool = False           # no source found for a long time — offer retry


class RequestOut(_ProxiedImage):
    id: int
    type: str
    foreignId: str
    title: str
    artist: Optional[str] = None
    imageUrl: Optional[str] = None
    status: str          # pending | downloading | available | failed | error
    createdAt: str
    pipeline: Optional[Pipeline] = None
    requestedBy: Optional[str] = None   # username; only populated for admins
    # Batch grouping (a whole artist / an imported playlist requested together).
    # batchReady/batchTotal count the batch's rows including cleared ones.
    batchId: Optional[int] = None
    batchTitle: Optional[str] = None
    batchKind: Optional[str] = None     # artist | playlist
    batchReady: Optional[int] = None
    batchTotal: Optional[int] = None
    releaseForeignId: Optional[str] = None   # the chosen edition (release MBID)
    editionLabel: Optional[str] = None       # "14-track edition"
    availableAt: Optional[str] = None        # first time it became available
    failureReason: Optional[str] = None      # short groupable reason when failed/error
    hidden: bool = False                     # cleared from the list (history only)


class RequestEvent(BaseModel):
    status: str
    at: str
    detail: Optional[str] = None


class HistoryPage(BaseModel):
    items: list[RequestOut]
    page: int
    pageSize: int
    total: int


class Me(BaseModel):
    username: str
    role: str            # admin | user


class User(BaseModel):
    id: int
    username: str
    role: str
    createdAt: str


class UserCreate(BaseModel):
    username: str
    password: str
    role: Literal["admin", "user"] = "user"


class PasswordChange(BaseModel):
    currentPassword: str
    newPassword: str


class Track(BaseModel):
    position: int                   # track number within its disc
    title: str
    durationMs: Optional[int] = None
    mediumNumber: int = 1           # disc number (1 unless a multi-disc release)


class DiscoverCategories(BaseModel):
    genres: list[str] = []      # most common genres in the unowned pool
    decades: list[int] = []     # decades present, newest first (e.g. 2020, 2010)


class ServiceLink(BaseModel):
    name: str
    url: str


class ActionResult(BaseModel):
    ok: bool = True
    message: Optional[str] = None


class Settings(BaseModel):
    quality: Optional[str] = None   # "mp3" | "flac"; null when the Soularr adapter is off
    ntfyTopic: Optional[str] = None
    ntfyUrl: Optional[str] = None


class SettingsIn(BaseModel):
    quality: Literal["mp3", "flac"]


class MonthStat(BaseModel):
    month: str          # YYYY-MM
    requested: int
    available: int
    failed: int


class ReasonCount(BaseModel):
    reason: str
    n: int


class ArtistCount(BaseModel):
    artist: str
    n: int


class UserStat(BaseModel):
    username: str
    requested: int
    available: int
    failed: int


class StatsOut(BaseModel):
    # Current (visible, not cleared) requests by status.
    total: int
    available: int
    pending: int
    downloading: int
    failed: int
    # History — every request ever, including cleared ones.
    allTime: int = 0
    successRate: Optional[float] = None          # available / (available + failed), 0..1
    medianHoursToAvailable: Optional[float] = None
    p90HoursToAvailable: Optional[float] = None
    byMonth: list[MonthStat] = []                # last 12 months, oldest first
    failureReasons: list[ReasonCount] = []
    topArtists: list[ArtistCount] = []
    byUser: Optional[list[UserStat]] = None      # admins only


# --- Request a whole artist --------------------------------------------------
ArtistScope = Literal["studio", "albums_eps", "everything"]


class RequestAllIn(BaseModel):
    scope: ArtistScope = "studio"
    # Also monitor the artist's future releases (Lidarr monitorNewItems="all").
    # Asked each time in the confirm dialog; off by default.
    includeFuture: bool = False


class RequestAllPreview(BaseModel):
    scope: ArtistScope
    artist: Optional[str] = None
    total: int                  # albums in this scope
    alreadyInLibrary: int
    alreadyRequested: int
    toRequest: int              # what a request-all would actually add
    titles: list[str] = []      # titles of the albums that would be requested
    # toRequest for every scope, so the dialog can label each option in one call.
    scopes: dict[str, int] = {}


class RequestAllOut(BaseModel):
    ok: bool = True
    message: Optional[str] = None
    batchId: Optional[int] = None     # None when there was nothing to request
    requested: int = 0
    alreadyInLibrary: int = 0
    alreadyRequested: int = 0


# --- Playlist import -------------------------------------------------------

class ImportSources(BaseModel):
    spotify: bool                   # SPOTIFY_CLIENT_ID/SECRET set on the server
    listenbrainz: bool = True
    text: bool = True
    csv: bool = True
    maxTracks: int


class ImportPreviewIn(BaseModel):
    # A Spotify / ListenBrainz link, pasted "Artist - Track" lines, or CSV text.
    text: Optional[str] = None
    url: Optional[str] = None       # alias for a link; `text` wins when both are set


class ImportAlbum(SearchResult):
    tracksMatched: int = 1          # playlist tracks that map to this album
    trackTitles: list[str] = []


class ImportResult(BaseModel):
    title: str
    source: str                     # spotify | listenbrainz | csv | text
    sourceUrl: Optional[str] = None
    totalTracks: int
    albums: list[ImportAlbum]
    unmatched: list[str]
    notice: Optional[str] = None    # e.g. "Only the first 500 of 812 tracks…"


class ImportProgress(BaseModel):
    done: int
    total: int


class ImportJob(BaseModel):
    jobId: str
    state: Literal["running", "done", "error"]
    progress: ImportProgress
    result: Optional[ImportResult] = None
    error: Optional[str] = None


class ImportConfirmIn(BaseModel):
    jobId: str
    foreignIds: list[str]


class ImportConfirmOut(BaseModel):
    batchId: Optional[int] = None
    queued: int
    skipped: int
