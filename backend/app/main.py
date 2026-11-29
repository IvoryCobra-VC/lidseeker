"""lidseeker — a music request backend (the 'seerr' for Lidarr)."""
import asyncio
import json as _json
import logging
import mimetypes
import os
from contextlib import asynccontextmanager
from typing import Optional

import bcrypt
import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import (
    __version__, auth, config, db, images, lidarr, notify, recommend, slskd, soularr_cfg,
    soularr_ctl,
)
from .ratelimit import SlidingWindowLimiter, client_ip, login_limiter
from .schemas import (
    ActionResult, DiscoverCategories, Edition, EditionIn, HistoryPage, LoginIn, Me, PasswordChange,
    Recommendations, RequestEvent, RequestIn, RequestOut, SearchResult, ServiceLink, Settings,
    SettingsIn, StatsOut, TokenOut,
    Track, User, UserCreate,
)
from .schemas import RequestAllIn, RequestAllOut, RequestAllPreview
from . import playlists
from .schemas import ImportConfirmIn, ImportConfirmOut, ImportJob, ImportPreviewIn, ImportSources

# Uvicorn only configures its own loggers; without this the app's log.info
# calls (give-up counter, slskd cleanup, …) are dropped at root level WARNING.
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per request is noise
log = logging.getLogger("lidseeker")

# Connected SSE clients — each is an asyncio.Queue the SSE endpoint drains.
_sse_subscribers: set[asyncio.Queue] = set()


def _broadcast(event_type: str, data: dict) -> None:
    """Push an SSE event to all connected browser/app clients. Fire-and-forget."""
    msg = f"event: {event_type}\ndata: {_json.dumps(data)}\n\n"
    dead: set[asyncio.Queue] = set()
    for q in _sse_subscribers:
        try:
            q.put_nowait(msg)
        except asyncio.QueueFull:
            dead.add(q)
    _sse_subscribers.difference_update(dead)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Startup
    db.init()
    db.baseline_notifications()   # don't notify for already-available requests
    _requeue_stranded_requests()  # recover any add that a restart interrupted
    # Always run: besides ntfy pushes it also tracks the give-up counter and
    # cleans up slskd searches, which must happen even if ntfy is disabled.
    asyncio.create_task(_status_loop())
    asyncio.create_task(_reconcile_loop())   # keep pending requests monitored
    asyncio.create_task(lidarr.warm_discover())  # first Discover open is instant
    asyncio.create_task(recommend.refresh_loop())  # "For you": build now, then daily
    try:
        yield
    finally:
        # Shutdown
        await lidarr.aclose()   # close the shared HTTP clients
        await recommend.aclose()
        await images.aclose()


app = FastAPI(title="lidseeker", version=__version__, lifespan=lifespan)


@app.exception_handler(httpx.HTTPError)
async def _upstream_error(_request: Request, exc: httpx.HTTPError) -> JSONResponse:
    """Lidarr or its metadata service hiccupped — surface a clean 502, not a 500."""
    log.warning("upstream Lidarr error: %s", exc)
    return JSONResponse(
        status_code=502,
        content={"detail": "Music service is temporarily unavailable. Please try again."},
    )

# App is a native client; allow any origin (auth is via Bearer token).
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)

# Baseline security headers for the served SPA. The token lives in localStorage
# (accepted tradeoff for a self-hosted JWT SPA), so a CSP is the pragmatic XSS
# mitigation. img-src allows any https host since album art comes from several
# CDNs (images.lidarr.audio, coverartarchive.org, ...); style-src needs
# 'unsafe-inline' for React inline styles.
_CSP = (
    "default-src 'self'; "
    "img-src 'self' https: data:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)
# Skip the CSP on the API docs — Swagger/ReDoc load assets + inline scripts that a
# strict 'self' policy would break.
_NO_CSP_PATHS = ("/docs", "/redoc", "/openapi.json")


def _public_base(request: Request) -> str:
    """The base URL clients reach us on ("https://music.example.com"), so image
    URLs in API responses are absolute. Behind a trusted reverse proxy, honour
    its X-Forwarded-Proto/Host (cloudflared/nginx terminate TLS)."""
    proto = request.url.scheme
    host = request.headers.get("host") or request.url.netloc
    if config.TRUST_PROXY:
        proto = (request.headers.get("x-forwarded-proto") or proto).split(",")[0].strip()
        host = (request.headers.get("x-forwarded-host") or host).split(",")[0].strip()
    return f"{proto}://{host}"


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    images.request_base.set(_public_base(request))
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if not request.url.path.startswith(_NO_CSP_PATHS):
        response.headers.setdefault("Content-Security-Policy", _CSP)
    if config.SECURITY_HSTS:
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    return response


def _requeue_stranded_requests() -> None:
    """A request whose add task was interrupted by a restart sits 'pending' with
    nothing in Lidarr forever. Re-dispatch the add for each so it completes."""
    stranded = db.pending_unprocessed()
    for row in stranded:
        asyncio.create_task(_process_request(row["id"], row["type"], row["foreign_id"]))
    if stranded:
        log.info("requeued %d request(s) stranded by a restart", len(stranded))


async def _status_loop() -> None:
    """Background poller. For each unresolved request it: refreshes live status
    from Lidarr; counts fruitless Soularr search cycles and gives up (marks
    'failed') after too many; and, once a request becomes available, pushes an
    ntfy notification and clears out its leftover slskd searches."""
    while True:
        await asyncio.sleep(config.NOTIFY_POLL_SECONDS)
        try:
            for row in db.list_requests():
                if row["status"] in ("available", "error", "failed"):
                    continue
                if not (row["lidarr_album_id"] or row["lidarr_artist_id"]):
                    continue
                live = await lidarr.request_status(
                    row["lidarr_album_id"], row["lidarr_artist_id"]
                )
                if live != row["status"]:
                    db.update_status(row["id"], live)
                    row["status"] = live
                    _broadcast("status_change", {"id": row["id"], "status": live})
                if live == "available":
                    continue
                await _track_search_attempts(row)
            # On-available side effects: notify once, then tidy up slskd searches.
            for row in db.unnotified_available():
                if notify.enabled():
                    await notify.publish(
                        "Ready to play",
                        f"🎵 {row['title']} — {row['artist'] or ''} is now available".strip(),
                    )
                db.mark_notified(row["id"])
                try:
                    n = await slskd.delete_searches_for(row["artist"])
                    if n:
                        log.info("cleaned up %d slskd search(es) for request %s", n, row["id"])
                except Exception:  # noqa: BLE001 — cleanup is best-effort
                    log.exception("slskd search cleanup failed for request %s", row["id"])
        except Exception:  # noqa: BLE001 — never let the loop die
            log.exception("status loop error")


async def _track_search_attempts(row: dict) -> None:
    """Count consecutive Soularr search cycles that turned up no source, and give
    up (mark the request 'failed') once we hit SEARCH_GIVE_UP_ATTEMPTS. A cycle
    only counts while the request is genuinely still searching with nothing in
    flight; any real progress resets the counter."""
    pipeline = await lidarr.request_pipeline(
        row["lidarr_album_id"], row["lidarr_artist_id"],
        row["artist"], row["status"], row["created_at"],
    )
    if pipeline["stage"] != "searching" or pipeline["failed"]:
        if row["search_attempts"]:
            db.reset_search_attempts(row["id"])
        return
    last = row["last_attempt_at"]
    if last and not _seconds_elapsed(last, config.SEARCH_ATTEMPT_INTERVAL_SECONDS):
        return
    attempts = (row["search_attempts"] or 0) + 1
    db.bump_search_attempt(row["id"], attempts)
    if attempts >= config.SEARCH_GIVE_UP_ATTEMPTS:
        db.update_status(
            row["id"], "failed", failure_reason=db.GAVE_UP_REASON.format(n=attempts)
        )
        log.info("request %s gave up after %d fruitless searches", row["id"], attempts)


def _seconds_elapsed(iso_ts: str, seconds: int) -> bool:
    from datetime import datetime, timezone
    try:
        t = datetime.fromisoformat(iso_ts)
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - t).total_seconds() >= seconds
    except ValueError:
        return True


async def _reconcile_loop() -> None:
    """Re-assert monitoring for not-yet-downloaded requests. Lidarr's scheduled
    'refresh all artists' periodically treats a freshly-added artist's albums as
    'new' and un-monitors them (monitorNewItems=none), which would silently
    un-want a pending request before Soularr grabs it. Re-enforce until the
    download lands; ensure_album_monitored is a cheap no-op once it's stable."""
    while True:
        await asyncio.sleep(config.RECONCILE_POLL_SECONDS)
        try:
            for row in db.list_requests():
                if row["status"] in ("available", "error", "failed"):
                    continue
                if not (row["lidarr_album_id"] and row["lidarr_artist_id"]):
                    continue
                await lidarr.ensure_album_monitored(
                    row["lidarr_artist_id"], row["lidarr_album_id"],
                    release_foreign_id=row.get("release_foreign_id"),
                    release_explicit=bool(row.get("release_explicit")),
                )
        except Exception:  # noqa: BLE001 — never let the loop die
            log.exception("reconcile loop error")


@app.get("/api/health")
async def health() -> JSONResponse:
    """Liveness + DB reachability. Returns 503 (so the Docker healthcheck fails)
    when the database is unreachable, instead of always claiming 'ok'."""
    db_ok = db.ping()
    return JSONResponse(
        status_code=200 if db_ok else 503,
        content={
            "status": "ok" if db_ok else "degraded",
            "db": db_ok,
            "version": __version__,
        },
    )


# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# Rate limiters — MusicBrainz: ~1 req/s; Lidarr: finite.
# login_limiter is imported from ratelimit; these guard search/discover.
# --------------------------------------------------------------------------
_rate_limit_search = SlidingWindowLimiter(max_events=20, window_seconds=10)
_rate_limit_discover = SlidingWindowLimiter(max_events=30, window_seconds=10)
_rate_limit_tracklist = SlidingWindowLimiter(max_events=30, window_seconds=10)


def _check_rate(limiter: SlidingWindowLimiter, request: Request) -> None:
    ip = client_ip(request)
    if limiter.is_blocked(ip):
        raise HTTPException(429, "Too many requests. Please wait a moment.")
    limiter.register(ip)


@app.post("/api/auth/login", response_model=TokenOut)
async def login(body: LoginIn, request: Request) -> TokenOut:
    ip = client_ip(request)
    if login_limiter.is_blocked(ip):
        raise HTTPException(429, "Too many failed logins. Try again in a few minutes.")
    user = auth.verify_credentials(body.username, body.password)
    if not user:
        login_limiter.register(ip)
        raise HTTPException(401, "Invalid credentials")
    # Clear the failure window on a successful login.
    login_limiter.clear(ip)
    return TokenOut(token=auth.issue_token(user))


_MIN_PASSWORD_LEN = 8


def _hash(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=12)).decode()


def _validate_password(password: str) -> None:
    if len(password or "") < _MIN_PASSWORD_LEN:
        raise HTTPException(
            400, f"Password must be at least {_MIN_PASSWORD_LEN} characters."
        )


@app.get("/api/me", response_model=Me)
async def me(user: auth.CurrentUser = Depends(auth.require_user)) -> dict:
    return {"username": user.username, "role": user.role}


@app.put("/api/me/password", response_model=ActionResult)
async def change_my_password(
    body: PasswordChange, user: auth.CurrentUser = Depends(auth.require_user)
) -> dict:
    if not auth.verify_credentials(user.username, body.currentPassword):
        raise HTTPException(400, "Current password is incorrect.")
    _validate_password(body.newPassword)
    db.set_user_password(user.id, _hash(body.newPassword))
    db.bump_token_version(user.id)   # sign every other session out
    return {"ok": True, "message": "Password changed."}


# --------------------------------------------------------------------------
# Users (admin only)
# --------------------------------------------------------------------------
@app.get("/api/users", response_model=list[User])
async def list_users(_admin: auth.CurrentUser = Depends(auth.require_admin)) -> list[dict]:
    return [
        {"id": u["id"], "username": u["username"], "role": u["role"], "createdAt": u["created_at"]}
        for u in db.list_users()
    ]


@app.post("/api/users", response_model=User)
async def create_user(
    body: UserCreate, _admin: auth.CurrentUser = Depends(auth.require_admin)
) -> dict:
    username = body.username.strip()
    if not username:
        raise HTTPException(400, "Username is required.")
    _validate_password(body.password)
    if db.get_user(username):
        raise HTTPException(409, "That username is already taken.")
    u = db.create_user(username, _hash(body.password), body.role)
    return {"id": u["id"], "username": u["username"], "role": u["role"], "createdAt": u["created_at"]}


@app.delete("/api/users/{uid}", response_model=ActionResult)
async def delete_user(
    uid: int, admin: auth.CurrentUser = Depends(auth.require_admin)
) -> dict:
    target = db.get_user_by_id(uid)
    if not target:
        raise HTTPException(404, "User not found.")
    if uid == admin.id:
        raise HTTPException(400, "You can't delete your own account.")
    if target["role"] == "admin" and db.count_admins() <= 1:
        raise HTTPException(400, "Can't delete the last admin.")
    db.delete_user(uid)
    return {"ok": True, "message": f"Removed {target['username']}."}


# --------------------------------------------------------------------------
# Search & browse
# --------------------------------------------------------------------------
@app.get("/api/search", response_model=list[SearchResult])
async def search(
    request: Request,
    term: str = Query(..., min_length=1),
    type: str = Query("album", pattern="^(artist|album|track)$"),
    _user: auth.CurrentUser = Depends(auth.require_user),
) -> list[dict]:
    _check_rate(_rate_limit_search, request)
    if type == "track":
        return await lidarr.search_tracks(term)
    return await lidarr.search(term, type)


@app.get("/api/artist/{foreign_id}/albums", response_model=list[SearchResult])
async def artist_albums(
    request: Request,
    foreign_id: str,
    _user: auth.CurrentUser = Depends(auth.require_user),
) -> list[dict]:
    _check_rate(_rate_limit_search, request)
    albums = await lidarr.artist_albums(foreign_id)
    _warm_images(albums)
    return albums


def _warm_images(items: list[dict]) -> None:
    """Start fetching these covers' thumbnails now, so the ones the client asks
    for next (it loads ~6 at a time as it scrolls) are already on their way."""
    task = asyncio.create_task(images.warm(i.get("imageUrl") for i in items))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


@app.get("/api/artist/{foreign_id}/similar", response_model=list[SearchResult])
async def similar_artists(
    request: Request,
    foreign_id: str,
    _user: auth.CurrentUser = Depends(auth.require_user),
) -> list[dict]:
    """Artists similar to this one (ListenBrainz, cached a week), each flagged
    inLibrary. Empty when recommendations are disabled or nothing is known."""
    _check_rate(_rate_limit_search, request)
    return await recommend.similar_for_artist(foreign_id)


@app.get("/api/album/{foreign_id}/tracks", response_model=list[Track])
async def album_tracks(
    request: Request,
    foreign_id: str,
    _user: auth.CurrentUser = Depends(auth.require_user),
) -> list[dict]:
    """Tracklist for an album (for the expandable song view)."""
    _check_rate(_rate_limit_tracklist, request)
    return await lidarr.album_tracks(foreign_id)


@app.get("/api/album/{foreign_id}/editions", response_model=list[Edition])
async def album_editions(
    request: Request,
    foreign_id: str,
    _user: auth.CurrentUser = Depends(auth.require_user),
) -> list[dict]:
    """The album's editions (releases grouped by track + disc count), the
    recommended one first — for the edition picker before requesting."""
    _check_rate(_rate_limit_tracklist, request)
    return await lidarr.album_editions(foreign_id)


# --------------------------------------------------------------------------
# Requests
# --------------------------------------------------------------------------
async def _process_request(req_id: int, type: str, foreign_id: str) -> None:
    try:
        if type == "album":
            row = db.get_request(req_id) or {}
            chosen = row.get("release_foreign_id")
            explicit = bool(row.get("release_explicit"))
            # No chosen edition (bulk rows, old clients) → request_album applies
            # the recommended one itself (loosely). A stored edition is pinned
            # strictly only if the user picked it.
            res = await (lidarr.request_album(foreign_id, release_foreign_id=chosen,
                                              explicit=explicit)
                         if chosen else lidarr.request_album(foreign_id))
            # If Lidarr never materialised the album under its artist (common for
            # Various Artists / compilation releases), there's nothing to monitor
            # or search — fail loudly so the request shows an error + Retry rather
            # than sitting "pending" forever.
            if not res.get("lidarr_album_id"):
                raise RuntimeError(
                    res.get("missing_reason")
                    or "Couldn't find this album in Lidarr to download — it may be a "
                    "compilation or have no matching release."
                )
        else:
            res = await lidarr.request_artist(foreign_id)
        status = await lidarr.request_status(
            res["lidarr_album_id"], res["lidarr_artist_id"]
        )
        db.upsert_request(
            type=type, foreign_id=foreign_id, title=res["title"],
            artist=res["artist"], image_url=res["imageUrl"],
            lidarr_artist_id=res["lidarr_artist_id"],
            lidarr_album_id=res["lidarr_album_id"], status=status,
        )
        if res.get("release_foreign_id"):
            db.set_request_release(req_id, res["release_foreign_id"], res.get("release_label"),
                                   explicit=bool(chosen and explicit))
    except Exception as e:  # noqa: BLE001 — surface failure on the request row
        log.exception("request %s failed", req_id)
        # Keep the title/art shown on the row — just flag the error + offer Retry.
        db.set_request_error(req_id, str(e), _failure_reason(e))


def _failure_reason(exc: Exception) -> str:
    """Short, groupable reason for the stats page (the full message stays in
    the row's `error`)."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"Lidarr returned HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError):
        return "Couldn't reach Lidarr"
    return db.short_reason(str(exc)) if str(exc).strip() else type(exc).__name__


# Strong refs to fire-and-forget tasks so they aren't garbage-collected mid-run.
_background_tasks: set[asyncio.Task] = set()


async def _process_sequentially(request_ids: list[int]) -> None:
    """Run the add pipeline for each request ONE AT A TIME. Bulk adds of the
    same (new) artist in parallel race to create it; one after another, the
    first adds the artist and the rest just monitor their album."""
    for rid in request_ids:
        row = db.get_request(rid)
        if not row or row["status"] != "pending":
            continue   # deleted or changed while queued
        await _process_request(rid, row["type"], row["foreign_id"])


def _batch_options(batch_id: int | None) -> dict:
    batch = db.get_batch(batch_id) if batch_id else None
    try:
        opts = _json.loads(batch["options_json"]) if batch and batch.get("options_json") else {}
    except ValueError:
        return {}
    return opts if isinstance(opts, dict) else {}


async def _process_batch(request_ids: list[int], batch_id: int | None) -> None:
    """Process a batch's rows one at a time, then apply batch-level options.

    `includeFuture` (request-all-artist) sets the artist's monitorNewItems to
    "all" only HERE — after the batch's albums have been processed, so the
    artist already exists in Lidarr. The add path itself always pins "none"
    (otherwise the add/refresh would monitor the whole back catalogue)."""
    await _process_sequentially(request_ids)
    if not _batch_options(batch_id).get("includeFuture"):
        return
    artist_ids = {
        row["lidarr_artist_id"] for rid in request_ids
        if (row := db.get_request(rid)) and row.get("lidarr_artist_id")
    }
    for artist_id in artist_ids:   # one artist per artist batch
        try:
            await lidarr.set_artist_monitor_new_items(artist_id, "all")
        except Exception:  # noqa: BLE001 — the albums are requested; this is a bonus
            log.exception("couldn't enable future releases for artist %s", artist_id)


async def _enqueue_albums(albums: list[dict], user: auth.CurrentUser, batch_id: int | None,
                          release_ids: dict[str, str] | None = None) -> list[dict]:
    """Bulk-request albums (SearchResult-shaped dicts: foreignId, title, artist,
    imageUrl, inLibrary). Upserts one pending row per album — skipping ones in
    the library, already requested, or repeated — tagged with `batch_id` and the
    chosen edition from `release_ids` ({foreignId: releaseForeignId}), then
    processes them sequentially in one background task. Returns the new rows."""
    active = db.active_request_foreign_ids()
    release_ids = release_ids or {}
    rows: list[dict] = []
    seen: set[str] = set()
    for album in albums:
        fid = album.get("foreignId")
        if not fid or fid in seen or fid in active or album.get("inLibrary"):
            continue
        seen.add(fid)
        rows.append(db.upsert_request(
            type="album", foreign_id=fid, title=album.get("title") or fid,
            artist=album.get("artist"), image_url=album.get("imageUrl"),
            lidarr_artist_id=None, lidarr_album_id=None, status="pending",
            user_id=user.id, batch_id=batch_id, release_foreign_id=release_ids.get(fid),
        ))
    if rows:
        task = asyncio.create_task(_process_batch([r["id"] for r in rows], batch_id))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
    return rows


@app.post("/api/request", response_model=RequestOut)
async def create_request(
    body: RequestIn,
    background: BackgroundTasks,
    user: auth.CurrentUser = Depends(auth.require_user),
) -> dict:
    req_type, foreign_id = body.type, body.foreignId

    # A song request currently fulfils by adding its parent album through the
    # proven album pipeline, so collapse it to an album request up front. (The
    # single-track download path will branch on body.mode == "track" here.)
    if req_type == "track":
        if not body.albumForeignId:
            raise HTTPException(400, "Track request requires albumForeignId")
        req_type, foreign_id = "album", body.albumForeignId

    # Legacy whole-artist request (old clients): fan out like Request all with
    # scope=everything and no future releases, and answer with the batch's
    # first new row so the response is still a valid RequestOut.
    if req_type == "artist":
        out, rows = await _request_all(foreign_id, RequestAllIn(scope="everything"), user)
        if not rows:
            raise HTTPException(409, out["message"])
        return _to_out(rows[0], batch=db.get_batch(out["batchId"]))

    # Fast metadata lookup so the request shows title/art immediately.
    if req_type == "album":
        info = await lidarr.lookup_album_by_id(foreign_id)
        if not info:
            raise HTTPException(404, "Album not found")
        norm = lidarr.normalize_album(info)
    else:
        info = await lidarr.lookup_artist_by_id(foreign_id)
        if not info:
            raise HTTPException(404, "Artist not found")
        norm = lidarr.normalize_artist(info)

    row = db.upsert_request(
        type=req_type, foreign_id=foreign_id, title=norm["title"],
        artist=norm["artist"], image_url=norm["imageUrl"],
        lidarr_artist_id=None, lidarr_album_id=None, status="pending",
        user_id=user.id,
        release_foreign_id=body.releaseForeignId if req_type == "album" else None,
    )
    if req_type == "album" and body.releaseForeignId:
        # The user picked this edition: pin it strictly (anyReleaseOk=false).
        db.set_request_release(row["id"], body.releaseForeignId, None, explicit=True)
    background.add_task(_process_request, row["id"], req_type, foreign_id)
    return _to_out(row)


# --------------------------------------------------------------------------
# Request a whole artist (fan-out into one album request per release)
# --------------------------------------------------------------------------
ARTIST_SCOPES = ("studio", "albums_eps", "everything")


def _in_scope(album: dict, scope: str) -> bool:
    """`studio` = plain studio albums; `albums_eps` = albums + EPs; both skip
    anything with a secondary type (compilation, live, soundtrack, remix, …).
    `everything` = every release the artist page lists."""
    if scope == "everything":
        return True
    allowed = {"Album"} if scope == "studio" else {"Album", "EP"}
    return album.get("albumType") in allowed and not album.get("secondaryTypes")


def _scope_counts(albums: list[dict], scope: str) -> dict:
    picked = [a for a in albums if a.get("foreignId") and _in_scope(a, scope)]
    in_lib = [a for a in picked if a.get("inLibrary")]
    req = [a for a in picked if not a.get("inLibrary") and a.get("requested")]
    todo = [a for a in picked if not a.get("inLibrary") and not a.get("requested")]
    return {"total": len(picked), "alreadyInLibrary": len(in_lib),
            "alreadyRequested": len(req), "toRequest": todo}


async def _artist_name(foreign_id: str, albums: list[dict]) -> str | None:
    for a in albums:
        if a.get("artist"):
            return a["artist"]
    info = await lidarr.lookup_artist_by_id(foreign_id)
    return info.get("artistName") if info else None


@app.get("/api/artist/{foreign_id}/request-all/preview", response_model=RequestAllPreview)
async def request_all_preview(
    request: Request,
    foreign_id: str,
    scope: str = Query("studio", pattern="^(studio|albums_eps|everything)$"),
    _user: auth.CurrentUser = Depends(auth.require_user),
) -> dict:
    """What "Request all" would do for each scope — counts plus the titles that
    would be requested for `scope` — so the confirm dialog can be specific."""
    _check_rate(_rate_limit_search, request)
    albums = await lidarr.artist_albums(foreign_id)
    counts = _scope_counts(albums, scope)
    return {
        "scope": scope,
        "artist": await _artist_name(foreign_id, albums) if albums else None,
        "total": counts["total"],
        "alreadyInLibrary": counts["alreadyInLibrary"],
        "alreadyRequested": counts["alreadyRequested"],
        "toRequest": len(counts["toRequest"]),
        "titles": [a.get("title") or a["foreignId"] for a in counts["toRequest"]],
        "scopes": {s: len(_scope_counts(albums, s)["toRequest"]) for s in ARTIST_SCOPES},
    }


async def _request_all(foreign_id: str, body: RequestAllIn,
                       user: auth.CurrentUser) -> tuple[dict, list[dict]]:
    albums = await lidarr.artist_albums(foreign_id)
    counts = _scope_counts(albums, body.scope)
    todo = counts["toRequest"]
    out = {"ok": True, "batchId": None, "requested": 0,
           "alreadyInLibrary": counts["alreadyInLibrary"],
           "alreadyRequested": counts["alreadyRequested"]}
    if not todo:
        out["message"] = ("Nothing new to request — everything in that scope is "
                          "already in your library or requested.")
        return out, []
    name = await _artist_name(foreign_id, albums) or foreign_id
    batch = db.create_batch(
        kind="artist", title=name, user_id=user.id, total=len(todo),
        options={"scope": body.scope, "includeFuture": body.includeFuture,
                 "artistForeignId": foreign_id},
    )
    rows = await _enqueue_albums(todo, user, batch["id"])
    if len(rows) != len(todo):
        db.set_batch_total(batch["id"], len(rows))
    out.update(batchId=batch["id"], requested=len(rows),
               message=f"Requested {len(rows)} release{'s' if len(rows) != 1 else ''} "
                       f"by {name}.")
    return out, rows


@app.post("/api/artist/{foreign_id}/request-all", response_model=RequestAllOut)
async def request_all(
    foreign_id: str,
    body: RequestAllIn,
    user: auth.CurrentUser = Depends(auth.require_user),
) -> dict:
    """Request every release of an artist in `scope`, as one album request each
    under a batch (kind=artist, titled with the artist's name). Skips albums
    already in the library or already requested."""
    out, _rows = await _request_all(foreign_id, body, user)
    return out


# --------------------------------------------------------------------------
# Playlist import (Spotify / ListenBrainz links, pasted lines, CSV)
# --------------------------------------------------------------------------
@app.get("/api/import/sources", response_model=ImportSources)
async def import_sources(_user: auth.CurrentUser = Depends(auth.require_user)) -> dict:
    return {"spotify": playlists.spotify_enabled(), "maxTracks": playlists.MAX_TRACKS}


@app.post("/api/import/preview", response_model=ImportJob)
async def import_preview(
    body: ImportPreviewIn, user: auth.CurrentUser = Depends(auth.require_user),
) -> dict:
    """Start resolving a playlist into albums; poll GET /api/import/{jobId}."""
    text = (body.text or body.url or "").strip()
    if not text:
        raise HTTPException(400, "Paste a playlist link or some \"Artist - Track\" lines.")
    if len(text) > playlists.MAX_TEXT_CHARS:
        raise HTTPException(413, "That's too much text — split it into smaller imports.")
    try:
        job = playlists.start_job(user.id, text)
    except playlists.TooManyJobs:
        raise HTTPException(429, "An import is already running — wait for it to finish.") from None
    return job.view()


@app.get("/api/import/{job_id}", response_model=ImportJob)
async def import_job(job_id: str, user: auth.CurrentUser = Depends(auth.require_user)) -> dict:
    job = playlists.get_job(job_id, user.id)
    if not job:
        raise HTTPException(404, "Import not found (it may have expired).")
    return job.view()


@app.post("/api/import/confirm", response_model=ImportConfirmOut)
async def import_confirm(
    body: ImportConfirmIn, user: auth.CurrentUser = Depends(auth.require_user),
) -> dict:
    """Request the ticked albums of a finished preview as one playlist batch."""
    job = playlists.get_job(body.jobId, user.id)
    if not job:
        raise HTTPException(404, "Import not found (it may have expired).")
    if job.state != "done" or not job.result:
        raise HTTPException(409, "This import hasn't finished resolving yet.")
    if job.confirmed:
        raise HTTPException(409, "This import was already requested.")
    wanted = set(body.foreignIds)
    active = db.active_request_foreign_ids()
    picked = [a for a in job.result["albums"] if a["foreignId"] in wanted]
    eligible = {a["foreignId"] for a in picked
                if not a.get("inLibrary") and a["foreignId"] not in active}
    if not eligible:
        return {"batchId": None, "queued": 0, "skipped": len(wanted)}
    job.confirmed = True
    batch = db.create_batch(kind="playlist", title=job.result["title"], user_id=user.id,
                            total=len(eligible), source_url=job.result.get("sourceUrl"))
    rows = await _enqueue_albums(picked, user, batch["id"])
    db.set_batch_total(batch["id"], len(rows))
    return {"batchId": batch["id"], "queued": len(rows), "skipped": len(wanted) - len(rows)}


# Resolve at most this many requests' live status concurrently. Bounds the burst
# of Lidarr/slskd calls when someone has a long request list.
_REQUESTS_CONCURRENCY = 8


@app.get("/api/requests", response_model=list[RequestOut])
async def list_requests(user: auth.CurrentUser = Depends(auth.require_user)) -> list[dict]:
    # Admins see everyone's requests (with the requester shown); others see only theirs.
    rows = db.list_requests() if user.is_admin else db.list_requests(user_id=user.id)
    names = db.usernames_by_id() if user.is_admin else {}
    batch_ids = sorted({r["batch_id"] for r in rows if r.get("batch_id")})
    batches = db.get_batches(batch_ids)
    progress = db.batch_progress(batch_ids)
    # Fetch Lidarr's download queue ONCE for the whole batch (not per row).
    queue_index = await lidarr.queue_index()
    # Native mode: warm the (TTL-cached) Lidarr blocklist once so every row's
    # pipeline reads it from cache instead of re-fetching it.
    if not config.SOULARR_ENABLED:
        await lidarr.blocklist_index()
    sem =asyncio.Semaphore(_REQUESTS_CONCURRENCY)

    async def _resolve(row: dict) -> dict:
        async with sem:
            # Refresh live status from Lidarr for resolved requests. 'error' and
            # 'failed' are terminal — don't let a 0% album flip them back to pending.
            if row["status"] not in ("error", "failed") and (
                row["lidarr_album_id"] or row["lidarr_artist_id"]
            ):
                live = await lidarr.request_status(
                    row["lidarr_album_id"], row["lidarr_artist_id"]
                )
                if live != row["status"]:
                    db.update_status(row["id"], live)
                    row["status"] = live
            # Detailed pipeline for the expandable My Requests view.
            pipeline = await lidarr.request_pipeline(
                row["lidarr_album_id"], row["lidarr_artist_id"],
                row["artist"], row["status"], row["created_at"],
                queue_index=queue_index,
            )
            return _to_out(
                row, pipeline, requested_by=names.get(row.get("user_id")),
                batch=batches.get(row.get("batch_id")),
                progress=progress.get(row.get("batch_id")),
            )

    # gather preserves input order, so rows stay newest-first.
    return await asyncio.gather(*(_resolve(row) for row in rows))


@app.delete("/api/requests/{rid}", response_model=ActionResult)
async def delete_request(rid: int, user: auth.CurrentUser = Depends(auth.require_user)) -> dict:
    """Remove a request and stop it being wanted (unmonitor the album)."""
    existing = db.get_request(rid)
    if not existing:
        raise HTTPException(404, "Request not found")
    if not user.is_admin and existing.get("user_id") != user.id:
        raise HTTPException(403, "That isn't your request.")
    row = db.delete_request(rid)
    warn = ""
    if row["lidarr_album_id"]:
        try:
            await lidarr.set_album_monitored([row["lidarr_album_id"]], False)
        except httpx.HTTPError as e:
            log.warning("delete_request %s: couldn't unmonitor album in Lidarr: %s", rid, e)
            warn = " (couldn't reach Lidarr to unmonitor it — it may still be wanted)"
    return {"ok": True, "message": "Request removed." + warn}


@app.post("/api/requests/{rid}/retry", response_model=ActionResult)
async def retry_request(
    rid: int, background: BackgroundTasks,
    user: auth.CurrentUser = Depends(auth.require_user),
) -> dict:
    """Un-stick a failed/stuck request: clear Soularr's denylist entry, re-monitor,
    re-search, and force a Soularr run. If the request never made it into Lidarr,
    re-run the whole add pipeline."""
    row = db.get_request(rid)
    if not row:
        raise HTTPException(404, "Request not found")
    if not user.is_admin and row.get("user_id") != user.id:
        raise HTTPException(403, "That isn't your request.")
    soularr_cfg.clear_denylist_entry(row["lidarr_album_id"])
    db.reset_search_attempts(rid)
    # Lidarr's own blocklist, in both modes (Soularr installs still hit it when
    # a Lidarr import fails). Best-effort: the re-search below still runs.
    cleared = 0
    try:
        cleared = await lidarr.clear_blocklist_for_album(row["lidarr_album_id"])
    except httpx.HTTPError as e:
        log.warning("retry_request %s: couldn't clear Lidarr blocklist: %s", rid, e)

    # Never got added to Lidarr (errored before the album resolved) — re-add it.
    if not row["lidarr_album_id"]:
        db.update_status(rid, "pending")
        background.add_task(_process_request, rid, row["type"], row["foreign_id"])
        return {"ok": True, "message": "Retrying — re-adding to Lidarr."}

    # Re-monitor + re-search. Surface a real error instead of a false "Retrying!".
    try:
        await lidarr.set_album_monitored([row["lidarr_album_id"]], True)
        if row["lidarr_artist_id"]:
            await lidarr.set_artist_monitored(row["lidarr_artist_id"], True)
        await lidarr.album_search([row["lidarr_album_id"]])
    except httpx.HTTPError as e:
        log.warning("retry_request %s: Lidarr re-monitor/search failed: %s", rid, e)
        raise HTTPException(503, "Couldn't reach Lidarr to retry — try again shortly.") from e
    if row["status"] in ("error", "failed"):
        db.update_status(rid, "pending")
    # Soularr adapter only: kick its cycle now. The AlbumSearch above already
    # nudged native clients, so a failed restart here is non-fatal — just log it.
    if config.SOULARR_ENABLED:
        try:
            await soularr_ctl.trigger_run()
        except Exception as e:  # noqa: BLE001
            log.warning("retry_request %s: Soularr trigger failed: %s", rid, e)
    if cleared:
        noun = "download" if cleared == 1 else "downloads"
        return {"ok": True, "message": f"Cleared {cleared} rejected {noun} — searching again."}
    return {"ok": True, "message": "Retrying — searching again now."}


@app.post("/api/requests/{rid}/edition", response_model=ActionResult)
async def change_edition(
    rid: int, body: EditionIn, background: BackgroundTasks,
    user: auth.CurrentUser = Depends(auth.require_user),
) -> dict:
    """Switch a not-yet-available album request to another edition (e.g. a
    28-track deluxe stuck half-imported → the 14-track original), then search
    again."""
    row = db.get_request(rid)
    if not row:
        raise HTTPException(404, "Request not found")
    if not user.is_admin and row.get("user_id") != user.id:
        raise HTTPException(403, "That isn't your request.")
    if row["type"] != "album":
        raise HTTPException(409, "Only album requests have editions.")
    if row["status"] == "available":
        raise HTTPException(409, "This album is already available.")
    edition = await lidarr.edition_for_release(row["foreign_id"], body.releaseForeignId)
    if not edition:
        raise HTTPException(400, "That isn't one of this album's editions.")
    label = edition["shortLabel"]

    album_id = row["lidarr_album_id"]
    if not album_id:
        # Not in Lidarr yet: the add pipeline picks the edition up from the row.
        db.set_request_release(rid, body.releaseForeignId, label, explicit=True)
        if row["status"] in ("error", "failed"):
            db.reset_search_attempts(rid)
            db.update_status(rid, "pending")
            background.add_task(_process_request, rid, row["type"], row["foreign_id"])
        return {"ok": True, "message": f"Switched to the {label}."}

    try:
        if not await lidarr.set_album_release(album_id, body.releaseForeignId, strict=True):
            raise HTTPException(409, "Lidarr doesn't list that edition for this album yet.")
        await lidarr.set_album_monitored([album_id], True)
        if row["lidarr_artist_id"]:
            await lidarr.set_artist_monitored(row["lidarr_artist_id"], True)
        await lidarr.album_search([album_id])
    except httpx.HTTPError as e:
        log.warning("change_edition %s: Lidarr update failed: %s", rid, e)
        raise HTTPException(503, "Couldn't reach Lidarr to change the edition.") from e
    db.set_request_release(rid, body.releaseForeignId, label, explicit=True)
    db.reset_search_attempts(rid)
    soularr_cfg.clear_denylist_entry(album_id)
    if row["status"] in ("error", "failed"):
        db.update_status(rid, "pending")
    if config.SOULARR_ENABLED:
        try:
            await soularr_ctl.trigger_run()
        except Exception as e:  # noqa: BLE001 — the AlbumSearch above already ran
            log.warning("change_edition %s: Soularr trigger failed: %s", rid, e)
    return {"ok": True, "message": f"Switched to the {label} — searching again."}


@app.get("/api/discover/categories", response_model=DiscoverCategories)
async def discover_categories(
    request: Request,
    genre: Optional[str] = Query(None),
    decade: Optional[int] = Query(None),
    _user: auth.CurrentUser = Depends(auth.require_user),
) -> dict:
    """Genre + decade chips for the Discover tab, each conditioned on the other
    active filter so the chips only offer combinations that have results."""
    _check_rate(_rate_limit_discover, request)
    return await lidarr.discover_categories(genre=genre, decade=decade)


@app.get("/api/discover", response_model=list[SearchResult])
async def discover(
    request: Request,
    genre: Optional[str] = Query(None),
    decade: Optional[int] = Query(None),
    _user: auth.CurrentUser = Depends(auth.require_user),
) -> list[dict]:
    """Unowned releases from artists in your library. No filter → newest first;
    a `genre` or `decade` browses that category instead."""
    _check_rate(_rate_limit_discover, request)
    return await lidarr.discover(genre=genre, decade=decade)


@app.get("/api/recommendations", response_model=Recommendations)
async def recommendations(_user: auth.CurrentUser = Depends(auth.require_user)) -> dict:
    """'Because you have X' artists, built in the background (startup + daily).
    `building` is true while the first build runs; `items` is then empty."""
    return recommend.recommendations()


@app.get("/api/settings", response_model=Settings)
async def get_settings(user: auth.CurrentUser = Depends(auth.require_user)) -> dict:
    # The ntfy topic is a shared secret (anyone with it reads the notifications),
    # so only admins see it — non-admins get nulls.
    return {
        "quality": soularr_cfg.get_quality(),
        "ntfyTopic": (config.NTFY_TOPIC or None) if user.is_admin else None,
        "ntfyUrl": (config.NTFY_URL or None) if user.is_admin else None,
    }


@app.put("/api/settings", response_model=ActionResult)
async def put_settings(
    body: SettingsIn, _user: auth.CurrentUser = Depends(auth.require_user)
) -> dict:
    if not config.SOULARR_ENABLED:
        raise HTTPException(409, "Quality control is only available with the Soularr adapter.")
    try:
        changed = soularr_cfg.set_quality(body.quality)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, f"Couldn't update quality: {e}") from e
    if changed:
        try:
            await soularr_ctl.trigger_run()   # restart Soularr to apply
        except Exception as e:  # noqa: BLE001
            log.warning("put_settings: Soularr restart failed: %s", e)
            return {
                "ok": True,
                "message": f"Quality set to {body.quality.upper()}, but Soularr "
                           "didn't restart — it'll apply on the next cycle.",
            }
    return {"ok": True, "message": f"Quality set to {body.quality.upper()}."}


@app.get("/api/services", response_model=list[ServiceLink])
async def services(_user: auth.CurrentUser = Depends(auth.require_user)) -> list[dict]:
    """Links to the pipeline services (from SERVICE_LINKS), shown under a request."""
    return config.SERVICE_LINKS


async def _search_now() -> None:
    """Kick off a search for every unresolved request, right now.

    Soularr adapter: restart the Soularr container so it re-runs its cycle.
    Native: ask Lidarr to search its indexers for the wanted albums (the
    download client takes it from there)."""
    if config.SOULARR_ENABLED:
        await soularr_ctl.trigger_run()
        return
    album_ids = [
        row["lidarr_album_id"]
        for row in db.list_requests()
        if row["lidarr_album_id"]
        and row["status"] not in ("available", "error", "failed")
    ]
    if album_ids:
        await lidarr.album_search(album_ids)


@app.post("/api/search-now", response_model=ActionResult)
@app.post("/api/soularr/run", response_model=ActionResult)  # legacy alias
async def search_now(_user: auth.CurrentUser = Depends(auth.require_user)) -> dict:
    """Force a search now instead of waiting for the next cycle."""
    try:
        await _search_now()
    except Exception as e:  # noqa: BLE001 — surface a clean error to the app
        log.warning("search-now failed: %s", e)
        raise HTTPException(503, "Couldn't start a search right now.") from e
    return {"ok": True, "message": "Searching now — this can take a minute."}


def _to_out(row: dict, pipeline: dict | None = None, requested_by: str | None = None,
            batch: dict | None = None, progress: dict | None = None) -> dict:
    return {
        "id": row["id"],
        "type": row["type"],
        "foreignId": row["foreign_id"],
        "title": row["title"],
        "artist": row["artist"],
        "imageUrl": row["image_url"],
        "status": row["status"],
        "createdAt": row["created_at"],
        "pipeline": pipeline,
        "requestedBy": requested_by,
        "batchId": row.get("batch_id"),
        "batchTitle": batch["title"] if batch else None,
        "batchKind": batch["kind"] if batch else None,
        "batchReady": progress["available"] if progress else None,
        "batchTotal": progress["total"] if progress else None,
        "releaseForeignId": row.get("release_foreign_id"),
        "editionLabel": row.get("release_label"),
        "availableAt": row.get("available_at"),
        "failureReason": row.get("failure_reason"),
        "hidden": bool(row.get("hidden")),
    }


# --------------------------------------------------------------------------
# SSE — real-time request status updates
# --------------------------------------------------------------------------
@app.get("/api/events", include_in_schema=False)
async def sse_stream(
    request: Request,
    token: Optional[str] = Query(None),
):
    """Server-Sent Events stream. Emits `status_change` and keepalive pings.

    EventSource cannot send custom headers, so auth is via a `?token=` query
    parameter — this is a well-established SSE pattern for JWT auth."""
    from fastapi.security import HTTPAuthorizationCredentials
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token or "")
    try:
        auth.require_user(creds)
    except Exception:
        return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=50)
    _sse_subscribers.add(queue)

    async def gen():
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=25.0)
                    yield msg
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            _sse_subscribers.discard(queue)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --------------------------------------------------------------------------
# Bulk clear + per-request search
# --------------------------------------------------------------------------
@app.post("/api/requests/clear-available", response_model=ActionResult)
async def clear_available(user: auth.CurrentUser = Depends(auth.require_user)) -> dict:
    """Clear all requests that are in the 'available' state off the list. They're
    hidden, not deleted, so they stay in History and the stats.

    Admins clear everyone's available requests; regular users clear only their own."""
    user_id = None if user.is_admin else user.id
    n = db.delete_available(user_id=user_id)
    _broadcast("requests_cleared", {"count": n})
    return {"ok": True, "message": f"Cleared {n} fulfilled request{'s' if n != 1 else ''}."}


@app.post("/api/requests/{rid}/search-now", response_model=ActionResult)
async def search_request_now(
    rid: int, background: BackgroundTasks,
    user: auth.CurrentUser = Depends(auth.require_user),
) -> dict:
    """Kick off a search for a single request right now."""
    row = db.get_request(rid)
    if not row:
        raise HTTPException(404, "Request not found")
    if not user.is_admin and row.get("user_id") != user.id:
        raise HTTPException(403, "That isn't your request.")
    if row["status"] == "available":
        raise HTTPException(409, "Request is already available.")
    if row["status"] in ("error", "failed"):
        raise HTTPException(409, "Use the retry action for failed requests.")
    try:
        if config.SOULARR_ENABLED:
            await soularr_ctl.trigger_run()
        elif row["lidarr_album_id"]:
            await lidarr.album_search([row["lidarr_album_id"]])
        else:
            raise HTTPException(409, "Request hasn't been matched to a Lidarr album yet.")
    except Exception as e:  # noqa: BLE001
        log.warning("search-now (rid=%s) failed: %s", rid, e)
        raise HTTPException(503, "Couldn't start a search right now.") from e
    return {"ok": True, "message": "Searching now — this can take a minute."}


# --------------------------------------------------------------------------
# Image thumbnails (signed URLs from images.proxied — no auth header needed)
# --------------------------------------------------------------------------
@app.get("/api/img/{key}/{w}", include_in_schema=False)
async def image_thumbnail(key: str, w: int) -> FileResponse:
    """A cached thumbnail by key. Keys are only issued by the API (see
    images.proxied), so this can never fetch a URL a client made up."""
    if not images.size_ok(w):
        raise HTTPException(404, "Not found")
    path = images.cached_path(key, w) if images.source_for(key) else None
    if path and not os.path.isfile(path):
        path = await images.get_thumbnail(images.source_for(key), w)
    if not path:
        raise HTTPException(404, "Image unavailable")
    # The key is the hash of the source URL, so the bytes never change.
    return FileResponse(path, media_type="image/webp",
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})


# --------------------------------------------------------------------------
# Stats
# --------------------------------------------------------------------------
@app.get("/api/stats", response_model=StatsOut)
async def stats(user: auth.CurrentUser = Depends(auth.require_user)) -> dict:
    """Request counts by status plus history stats (success rate, time to
    available, per month, failure reasons, top artists). Admins see everyone's
    (and a per-user breakdown); other users see their own."""
    return db.request_stats(user_id=None if user.is_admin else user.id)


@app.get("/api/requests/history", response_model=HistoryPage)
async def request_history(
    status: Optional[str] = Query(None, pattern="^(pending|downloading|available|failed|error)$"),
    q: Optional[str] = Query(None, max_length=200),
    page: int = Query(1, ge=1),
    user: auth.CurrentUser = Depends(auth.require_user),
) -> dict:
    """Every request including cleared ones, newest first, 50 a page. No live
    Lidarr lookups — this is the record, not the pipeline."""
    rows, total = db.request_history(
        user_id=None if user.is_admin else user.id, status=status,
        q=(q or "").strip() or None, page=page,
    )
    names = db.usernames_by_id() if user.is_admin else {}
    batch_ids = sorted({r["batch_id"] for r in rows if r.get("batch_id")})
    batches = db.get_batches(batch_ids)
    progress = db.batch_progress(batch_ids)
    return {
        "items": [
            _to_out(r, requested_by=names.get(r.get("user_id")),
                    batch=batches.get(r.get("batch_id")),
                    progress=progress.get(r.get("batch_id")))
            for r in rows
        ],
        "page": page,
        "pageSize": db.HISTORY_PAGE_SIZE,
        "total": total,
    }


@app.get("/api/requests/{rid}/events", response_model=list[RequestEvent])
async def request_events(rid: int, user: auth.CurrentUser = Depends(auth.require_user)) -> list[dict]:
    """The request's status timeline, oldest first."""
    row = db.get_request(rid)
    if not row:
        raise HTTPException(404, "Request not found")
    if not user.is_admin and row.get("user_id") != user.id:
        raise HTTPException(403, "That isn't your request.")
    return db.request_events(rid)


# --------------------------------------------------------------------------
# Web UI (the built SPA). Registered LAST so every /api route + /docs win.
# --------------------------------------------------------------------------
_WEB_DIR = os.path.join(os.path.dirname(__file__), "..", "web")
if os.path.isdir(_WEB_DIR):
    mimetypes.add_type("application/manifest+json", ".webmanifest")
    _assets = os.path.join(_WEB_DIR, "assets")
    if os.path.isdir(_assets):
        app.mount("/assets", StaticFiles(directory=_assets), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def _spa(full_path: str) -> FileResponse:
        # Unknown /api paths stay JSON 404s, not the HTML shell.
        if full_path.startswith("api/") or full_path in ("api", "docs", "openapi.json", "redoc"):
            raise HTTPException(404, "Not found")
        # Serve a real file (favicon, etc.) if present, else the SPA shell so
        # client-side routes like /requests load correctly on a hard refresh.
        candidate = os.path.normpath(os.path.join(_WEB_DIR, full_path))
        if full_path and candidate.startswith(os.path.abspath(_WEB_DIR)) and os.path.isfile(candidate):
            return FileResponse(candidate)
        return FileResponse(os.path.join(_WEB_DIR, "index.html"))
