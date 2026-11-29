"""SQLite storage for music requests."""
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from . import config

_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    type             TEXT NOT NULL,
    foreign_id       TEXT NOT NULL,
    title            TEXT,
    artist           TEXT,
    image_url        TEXT,
    lidarr_artist_id INTEGER,
    lidarr_album_id  INTEGER,
    status           TEXT NOT NULL DEFAULT 'pending',
    error            TEXT,
    created_at       TEXT NOT NULL,
    notified         INTEGER NOT NULL DEFAULT 0,
    search_attempts  INTEGER NOT NULL DEFAULT 0,
    last_attempt_at  TEXT,
    UNIQUE(type, foreign_id)
);

CREATE INDEX IF NOT EXISTS idx_requests_status ON requests(status);

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'user',
    created_at    TEXT NOT NULL,
    token_version INTEGER NOT NULL DEFAULT 0
);

-- A group of requests made together (a whole artist, an imported playlist),
-- so clients can show them under one "Artist: X — 3/12 ready" header.
CREATE TABLE IF NOT EXISTS batches (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL,           -- 'artist' | 'playlist'
    title        TEXT NOT NULL,
    source_url   TEXT,
    user_id      INTEGER,
    created_at   TEXT NOT NULL,
    total        INTEGER NOT NULL DEFAULT 0,
    options_json TEXT
);

-- Every status a request has been through, for history, stats and the
-- expanded-row timeline. Written only via record_status() / _record().
CREATE TABLE IF NOT EXISTS request_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id INTEGER NOT NULL,
    status     TEXT NOT NULL,
    at         TEXT NOT NULL,
    detail     TEXT
);

CREATE INDEX IF NOT EXISTS idx_request_events_request ON request_events(request_id);

-- Similar-artist lookups (ListenBrainz / Last.fm) per seed artist MBID, kept a
-- week so recommendation rebuilds don't re-ask the upstream service.
-- Artist photo URL per MusicBrainz artist id ('' = none found), from the
-- Lidarr metadata server, so lists of non-library artists can show a picture.
CREATE TABLE IF NOT EXISTS artist_image_cache (
    mbid       TEXT PRIMARY KEY,
    url        TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

-- Source URL for each image thumbnail key the API has handed out
-- (/api/img/<key>/<size> only ever fetches URLs registered here).
CREATE TABLE IF NOT EXISTS image_sources (
    key        TEXT PRIMARY KEY,
    url        TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS similar_cache (
    mbid         TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    fetched_at   TEXT NOT NULL
);
"""

# Short, groupable failure reason recorded when the give-up counter fires.
GAVE_UP_REASON = "No source found after {n} searches"


def ping() -> bool:
    """True if the database is reachable — backs an honest /api/health."""
    try:
        with _conn() as c:
            c.execute("SELECT 1")
        return True
    except sqlite3.Error:
        return False


def init() -> None:
    os.makedirs(os.path.dirname(config.DB_PATH), exist_ok=True)
    with _conn() as c:
        # WAL lets the background loops read/write without blocking request
        # handlers (and vice-versa); it's a persistent DB property, set once.
        c.execute("PRAGMA journal_mode=WAL")
        had_events = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='request_events'"
        ).fetchone()
        c.executescript(_SCHEMA)
        # Lightweight migration for existing DBs.
        cols = {r[1] for r in c.execute("PRAGMA table_info(requests)")}
        if "notified" not in cols:
            c.execute("ALTER TABLE requests ADD COLUMN notified INTEGER NOT NULL DEFAULT 0")
        if "search_attempts" not in cols:
            c.execute("ALTER TABLE requests ADD COLUMN search_attempts INTEGER NOT NULL DEFAULT 0")
        if "last_attempt_at" not in cols:
            c.execute("ALTER TABLE requests ADD COLUMN last_attempt_at TEXT")
        if "user_id" not in cols:
            c.execute("ALTER TABLE requests ADD COLUMN user_id INTEGER")
        if "batch_id" not in cols:
            c.execute("ALTER TABLE requests ADD COLUMN batch_id INTEGER")
        if "release_foreign_id" not in cols:
            c.execute("ALTER TABLE requests ADD COLUMN release_foreign_id TEXT")
        if "release_label" not in cols:   # the chosen edition, readable
            c.execute("ALTER TABLE requests ADD COLUMN release_label TEXT")
        if "release_explicit" not in cols:   # 1 = the user picked the edition
            c.execute(
                "ALTER TABLE requests ADD COLUMN release_explicit INTEGER NOT NULL DEFAULT 0"
            )
        if "hidden" not in cols:
            c.execute("ALTER TABLE requests ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0")
        if "available_at" not in cols:
            c.execute("ALTER TABLE requests ADD COLUMN available_at TEXT")
        if "failure_reason" not in cols:
            c.execute("ALTER TABLE requests ADD COLUMN failure_reason TEXT")
            # Give existing failures a groupable reason for the stats page.
            c.execute(
                "UPDATE requests SET failure_reason='No source found' WHERE status='failed'"
            )
            for r in c.execute("SELECT id, error FROM requests WHERE status='error'").fetchall():
                c.execute(
                    "UPDATE requests SET failure_reason=? WHERE id=?",
                    (short_reason(r["error"]), r["id"]),
                )
        # Indexes added after their columns exist (safe as CREATE INDEX IF NOT EXISTS).
        c.execute("CREATE INDEX IF NOT EXISTS idx_requests_user_id ON requests(user_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_requests_batch_id ON requests(batch_id)")
        if not had_events:
            # History starts now: one event per existing request at its created_at
            # with its current status. available_at stays NULL for these old rows,
            # so they're left out of the time-to-available stats.
            c.execute(
                "INSERT INTO request_events (request_id, status, at, detail) "
                "SELECT id, status, created_at, failure_reason FROM requests ORDER BY id"
            )
        ucols = {r[1] for r in c.execute("PRAGMA table_info(users)")}
        if "token_version" not in ucols:
            c.execute(
                "ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0"
            )
    seed_admin_from_env()


def seed_admin_from_env() -> None:
    """Bootstrap the first admin from APP_USER/APP_PASS_HASH when there are no
    users yet, so existing single-user deployments keep working and become the
    admin. Existing requests are attributed to that admin."""
    if not config.APP_PASS_HASH:
        return
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as c:
        if c.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0:
            return
        cur = c.execute(
            "INSERT INTO users (username, password_hash, role, created_at) VALUES (?,?,?,?)",
            (config.APP_USER, config.APP_PASS_HASH, "admin", now),
        )
        c.execute("UPDATE requests SET user_id=? WHERE user_id IS NULL", (cur.lastrowid,))


@contextmanager
def _conn():
    # timeout is SQLite's busy-timeout: wait up to 10s for a lock instead of
    # raising "database is locked" immediately under concurrent writers.
    conn = sqlite3.connect(config.DB_PATH, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def upsert_request(*, type: str, foreign_id: str, title: str, artist: str | None,
                   image_url: str | None, lidarr_artist_id: int | None,
                   lidarr_album_id: int | None, status: str,
                   error: str | None = None, user_id: int | None = None,
                   batch_id: int | None = None,
                   release_foreign_id: str | None = None) -> dict:
    now = _now()
    with _conn() as c:
        c.execute(
            """
            INSERT INTO requests (type, foreign_id, title, artist, image_url,
                                  lidarr_artist_id, lidarr_album_id, status, error,
                                  created_at, user_id, batch_id, release_foreign_id)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(type, foreign_id) DO UPDATE SET
                title=excluded.title, artist=excluded.artist, image_url=excluded.image_url,
                lidarr_artist_id=excluded.lidarr_artist_id,
                lidarr_album_id=excluded.lidarr_album_id,
                status=excluded.status, error=excluded.error,
                -- the latest requester owns it
                user_id=COALESCE(excluded.user_id, requests.user_id),
                batch_id=COALESCE(excluded.batch_id, requests.batch_id),
                release_foreign_id=COALESCE(excluded.release_foreign_id,
                                            requests.release_foreign_id),
                -- a (re)request brings a cleared row back and drops old failures
                hidden=0, failure_reason=NULL,
                -- a (re)request starts the give-up clock fresh
                search_attempts=0, last_attempt_at=NULL
            """,
            (type, foreign_id, title, artist, image_url, lidarr_artist_id,
             lidarr_album_id, status, error, now, user_id, batch_id, release_foreign_id),
        )
        rid = c.execute(
            "SELECT id FROM requests WHERE type=? AND foreign_id=?", (type, foreign_id)
        ).fetchone()["id"]
        _record(c, rid, status, error)
        return dict(c.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def short_reason(message: str | None, limit: int = 80) -> str:
    """A short, groupable failure reason from an error message: its first
    sentence/clause, capped. Keeps the stats page's "why things fail" readable."""
    text = (message or "").strip()
    text = text.splitlines()[0] if text else ""
    for sep in (". ", " — ", ": "):
        if sep in text:
            text = text.split(sep, 1)[0]
            break
    text = text.rstrip(".").strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text or "Unknown error"


def _record(c: sqlite3.Connection, request_id: int, status: str,
            detail: str | None = None) -> None:
    """Append a status event (skipping a repeat of the latest status that adds
    no detail) and stamp available_at the first time a request lands."""
    last = c.execute(
        "SELECT status FROM request_events WHERE request_id=? ORDER BY id DESC LIMIT 1",
        (request_id,),
    ).fetchone()
    now = _now()
    if last is None or last["status"] != status or detail:
        c.execute(
            "INSERT INTO request_events (request_id, status, at, detail) VALUES (?,?,?,?)",
            (request_id, status, now, detail),
        )
    if status == "available":
        c.execute(
            "UPDATE requests SET available_at=? WHERE id=? AND available_at IS NULL",
            (now, request_id),
        )


def record_status(request_id: int, status: str, detail: str | None = None) -> None:
    """Record that a request reached `status` (history + available_at). Every
    status write goes through this — update_status, set_request_error and
    upsert_request all call it."""
    with _conn() as c:
        _record(c, request_id, status, detail)


def list_requests(user_id: int | None = None) -> list[dict]:
    """All visible (not cleared) requests, or just one user's when user_id is given."""
    with _conn() as c:
        if user_id is None:
            rows = c.execute(
                "SELECT * FROM requests WHERE hidden=0 ORDER BY created_at DESC"
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM requests WHERE hidden=0 AND user_id=? ORDER BY created_at DESC",
                (user_id,),
            ).fetchall()
        return [dict(r) for r in rows]


def update_status(request_id: int, status: str, *, failure_reason: str | None = None) -> None:
    """Set a request's status. `failure_reason` (e.g. on give-up) is stored on
    the row and as the event detail so stats can group failures; any status
    change without one clears the row's reason."""
    with _conn() as c:
        c.execute(
            "UPDATE requests SET status=?, failure_reason=? WHERE id=?",
            (status, failure_reason, request_id),
        )
        _record(c, request_id, status, failure_reason)


def set_request_error(request_id: int, message: str, reason: str | None = None) -> None:
    """Mark a request errored WITHOUT clobbering its title/art (so the row still
    shows what was requested, with a Retry). `reason` is the short groupable
    form for stats (derived from `message` when not given)."""
    reason = reason or short_reason(message)
    with _conn() as c:
        c.execute(
            "UPDATE requests SET status='error', error=?, failure_reason=? WHERE id=?",
            (message, reason, request_id),
        )
        _record(c, request_id, "error", reason)


def get_request(request_id: int) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
        return dict(row) if row else None


def set_request_release(request_id: int, release_foreign_id: str | None,
                        release_label: str | None, explicit: bool = False) -> None:
    """Store the edition (release MBID + readable label) a request targets.
    `explicit` = the user picked it (pinned strictly) vs an auto-applied
    recommendation (pinned loosely)."""
    with _conn() as c:
        c.execute(
            "UPDATE requests SET release_foreign_id=?, release_label=?, release_explicit=? "
            "WHERE id=?",
            (release_foreign_id, release_label, 1 if explicit else 0, request_id),
        )


def delete_request(request_id: int) -> dict | None:
    """A real delete (row + its history) — unlike "Clear fulfilled", which hides."""
    with _conn() as c:
        row = c.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
        if row:
            c.execute("DELETE FROM requests WHERE id=?", (request_id,))
            c.execute("DELETE FROM request_events WHERE request_id=?", (request_id,))
        return dict(row) if row else None


def bump_search_attempt(request_id: int, attempts: int) -> None:
    """Record one more fruitless search cycle and stamp the time it happened."""
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as c:
        c.execute(
            "UPDATE requests SET search_attempts=?, last_attempt_at=? WHERE id=?",
            (attempts, now, request_id),
        )


def reset_search_attempts(request_id: int) -> None:
    """A source was found (request is progressing) — clear the give-up counter."""
    with _conn() as c:
        c.execute(
            "UPDATE requests SET search_attempts=0, last_attempt_at=NULL WHERE id=?",
            (request_id,),
        )


def mark_notified(request_id: int) -> None:
    with _conn() as c:
        c.execute("UPDATE requests SET notified=1 WHERE id=?", (request_id,))


def baseline_notifications() -> None:
    """At startup, treat all currently-available requests as already notified so
    we only push on NEW transitions, not for the existing backlog."""
    with _conn() as c:
        c.execute("UPDATE requests SET notified=1 WHERE status='available'")


def unnotified_available() -> list[dict]:
    """Resolved-as-available requests we haven't pushed a notification for yet."""
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM requests WHERE status='available' AND notified=0"
        ).fetchall()
        return [dict(r) for r in rows]


def pending_unprocessed() -> list[dict]:
    """Requests still 'pending' with nothing added to Lidarr yet — i.e. their
    add task never finished (the container restarted mid-add). Used to requeue
    them on startup so they can't be stranded forever."""
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM requests WHERE status='pending' AND lidarr_album_id IS NULL "
            "AND lidarr_artist_id IS NULL"
        ).fetchall()
        return [dict(r) for r in rows]


def active_request_foreign_ids() -> set[str]:
    """foreign_ids of requests that are live, so the UI can lock albums already
    being requested and avoid duplicates. Excludes terminal failures ('error' and
    'failed') so the user can re-request an album we gave up on."""
    with _conn() as c:
        rows = c.execute(
            "SELECT foreign_id FROM requests WHERE hidden=0 "
            "AND status NOT IN ('error', 'failed')"
        ).fetchall()
        return {r["foreign_id"] for r in rows}


def delete_available(user_id: int | None = None) -> int:
    """"Clear fulfilled": HIDE every visible 'available' request (it drops off
    the Requests list but stays in history + stats). If user_id is given, only
    that user's. Returns how many were cleared."""
    with _conn() as c:
        if user_id is None:
            cur = c.execute(
                "UPDATE requests SET hidden=1 WHERE status='available' AND hidden=0"
            )
        else:
            cur = c.execute(
                "UPDATE requests SET hidden=1 WHERE status='available' AND hidden=0 "
                "AND user_id=?", (user_id,)
            )
        return cur.rowcount


def request_events(request_id: int) -> list[dict]:
    """A request's status timeline, oldest first."""
    with _conn() as c:
        rows = c.execute(
            "SELECT status, at, detail FROM request_events WHERE request_id=? ORDER BY id",
            (request_id,),
        ).fetchall()
        return [dict(r) for r in rows]


HISTORY_PAGE_SIZE = 50


def request_history(user_id: int | None = None, status: str | None = None,
                    q: str | None = None, page: int = 1,
                    page_size: int = HISTORY_PAGE_SIZE) -> tuple[list[dict], int]:
    """Every request INCLUDING cleared (hidden) ones, newest first, one page.
    `status` 'failed' also matches 'error'; `q` matches title or artist.
    Returns (rows, total matching)."""
    where: list[str] = []
    args: list = []
    if user_id is not None:
        where.append("user_id=?")
        args.append(user_id)
    if status:
        statuses = ("failed", "error") if status in ("failed", "error") else (status,)
        where.append(f"status IN ({','.join('?' * len(statuses))})")
        args.extend(statuses)
    if q:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("(title LIKE ? ESCAPE '\\' OR artist LIKE ? ESCAPE '\\')")
        args.extend([like, like])
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    page = max(1, page)
    with _conn() as c:
        total = c.execute(f"SELECT COUNT(*) FROM requests{clause}", args).fetchone()[0]
        rows = c.execute(
            f"SELECT * FROM requests{clause} ORDER BY created_at DESC, id DESC "
            "LIMIT ? OFFSET ?",
            [*args, page_size, (page - 1) * page_size],
        ).fetchall()
    return [dict(r) for r in rows], total


def _is_failed(status: str) -> bool:
    return status in ("failed", "error")


def request_stats(user_id: int | None = None) -> dict:
    """The dashboard summary. The original counts (total/available/pending/
    downloading/failed) cover visible requests; the history stats cover every
    request including cleared ones. Scoped to one user when user_id is given —
    byUser is only filled for the everyone view (admins)."""
    scope, args = ("WHERE user_id=?", [user_id]) if user_id is not None else ("", [])
    with _conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT status, artist, created_at, available_at, hidden, user_id "
            f"FROM requests {scope}", args,
        ).fetchall()]
        reasons = c.execute(
            "SELECT e.detail AS reason, COUNT(*) AS n FROM request_events e "
            "JOIN requests r ON r.id = e.request_id "
            "WHERE e.status IN ('failed', 'error') AND e.detail IS NOT NULL "
            + ("AND r.user_id=? " if user_id is not None else "")
            + "GROUP BY e.detail ORDER BY n DESC, e.detail LIMIT 10",
            args,
        ).fetchall()
        names = {} if user_id is not None else {
            r["id"]: r["username"] for r in c.execute("SELECT id, username FROM users")
        }

    counts: dict[str, int] = {}
    for r in rows:
        if not r["hidden"]:
            counts[r["status"]] = counts.get(r["status"], 0) + 1

    done = [r for r in rows if r["status"] == "available"]
    finished = len(done) + sum(1 for r in rows if _is_failed(r["status"]))
    hours = sorted(
        h for h in (_hours_between(r["created_at"], r["available_at"]) for r in done)
        if h is not None
    )

    def _tally(bucket: dict, status: str) -> None:
        bucket["requested"] += 1
        if status == "available":
            bucket["available"] += 1
        elif _is_failed(status):
            bucket["failed"] += 1

    # Last 12 calendar months, oldest first, zero-filled. A request counts in the
    # month it was made; available/failed is its outcome so far.
    now = datetime.now(timezone.utc)
    months: list[str] = []
    y, m = now.year, now.month
    for _ in range(12):
        months.append(f"{y:04d}-{m:02d}")
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    months.reverse()
    by_month = {k: {"month": k, "requested": 0, "available": 0, "failed": 0} for k in months}
    for r in rows:
        bucket = by_month.get((r["created_at"] or "")[:7])
        if bucket is not None:
            _tally(bucket, r["status"])

    artists: dict[str, int] = {}
    for r in rows:
        if r["artist"]:
            artists[r["artist"]] = artists.get(r["artist"], 0) + 1
    top_artists = [
        {"artist": a, "n": n}
        for a, n in sorted(artists.items(), key=lambda kv: (-kv[1], kv[0].lower()))[:10]
    ]

    by_user = None
    if user_id is None:
        per: dict[str, dict] = {}
        for r in rows:
            name = names.get(r["user_id"], "unknown")
            _tally(per.setdefault(
                name, {"username": name, "requested": 0, "available": 0, "failed": 0}
            ), r["status"])
        by_user = sorted(per.values(), key=lambda u: (-u["requested"], u["username"]))

    return {
        "total": sum(counts.values()),
        "available": counts.get("available", 0),
        "pending": counts.get("pending", 0),
        "downloading": counts.get("downloading", 0),
        "failed": counts.get("failed", 0) + counts.get("error", 0),
        "allTime": len(rows),
        "successRate": round(len(done) / finished, 4) if finished else None,
        "medianHoursToAvailable": _percentile(hours, 0.5),
        "p90HoursToAvailable": _percentile(hours, 0.9),
        "byMonth": [by_month[k] for k in months],
        "failureReasons": [{"reason": r["reason"], "n": r["n"]} for r in reasons],
        "topArtists": top_artists,
        "byUser": by_user,
    }


def _hours_between(start: str | None, end: str | None) -> float | None:
    if not (start and end):
        return None
    try:
        a, b = datetime.fromisoformat(start), datetime.fromisoformat(end)
    except ValueError:
        return None
    if a.tzinfo is None:
        a = a.replace(tzinfo=timezone.utc)
    if b.tzinfo is None:
        b = b.replace(tzinfo=timezone.utc)
    return max(0.0, (b - a).total_seconds() / 3600)


def _percentile(sorted_vals: list[float], p: float) -> float | None:
    """Linear-interpolated percentile of an already-sorted list (None if empty)."""
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * p
    lo = int(k)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo), 2)


# --------------------------------------------------------------------------
# Batches — a whole artist / an imported playlist requested in one go
# --------------------------------------------------------------------------
def create_batch(*, kind: str, title: str, user_id: int | None, total: int = 0,
                 source_url: str | None = None, options: dict | None = None) -> dict:
    """New batch row. `kind` is 'artist' | 'playlist'; `options` is stored as
    JSON (e.g. {"scope": "studio", "includeFuture": false})."""
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO batches (kind, title, source_url, user_id, created_at, total, "
            "options_json) VALUES (?,?,?,?,?,?,?)",
            (kind, title, source_url, user_id, _now(), total,
             json.dumps(options) if options is not None else None),
        )
        return dict(c.execute("SELECT * FROM batches WHERE id=?", (cur.lastrowid,)).fetchone())


def get_batch(batch_id: int) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        return dict(row) if row else None


def get_batches(batch_ids: list[int]) -> dict[int, dict]:
    """{id: batch row} for the given ids (missing ids are left out)."""
    if not batch_ids:
        return {}
    with _conn() as c:
        rows = c.execute(
            f"SELECT * FROM batches WHERE id IN ({','.join('?' * len(batch_ids))})",
            list(batch_ids),
        ).fetchall()
        return {r["id"]: dict(r) for r in rows}


def set_batch_total(batch_id: int, total: int) -> None:
    with _conn() as c:
        c.execute("UPDATE batches SET total=? WHERE id=?", (total, batch_id))


def list_batches(user_id: int | None = None) -> list[dict]:
    """All batches (or one user's), newest first."""
    with _conn() as c:
        if user_id is None:
            rows = c.execute("SELECT * FROM batches ORDER BY created_at DESC, id DESC")
        else:
            rows = c.execute(
                "SELECT * FROM batches WHERE user_id=? ORDER BY created_at DESC, id DESC",
                (user_id,),
            )
        return [dict(r) for r in rows.fetchall()]


def batch_progress(batch_ids: list[int] | None = None) -> dict[int, dict]:
    """Per-batch counts over its request rows, INCLUDING cleared ones (so an
    "x/y ready" header doesn't shrink when fulfilled rows are cleared):
    {batch_id: {"total", "available", "failed", "active"}}. All batches when
    batch_ids is None."""
    sql = (
        "SELECT batch_id, COUNT(*) AS total, "
        "SUM(status='available') AS available, "
        "SUM(status IN ('failed','error')) AS failed "
        "FROM requests WHERE batch_id IS NOT NULL"
    )
    args: list = []
    if batch_ids is not None:
        if not batch_ids:
            return {}
        sql += f" AND batch_id IN ({','.join('?' * len(batch_ids))})"
        args = list(batch_ids)
    with _conn() as c:
        rows = c.execute(sql + " GROUP BY batch_id", args).fetchall()
    out = {}
    for r in rows:
        available, failed = r["available"] or 0, r["failed"] or 0
        out[r["batch_id"]] = {
            "total": r["total"], "available": available, "failed": failed,
            "active": r["total"] - available - failed,
        }
    return out


# --------------------------------------------------------------------------
# Users
# --------------------------------------------------------------------------
def get_similar_cache(mbid: str) -> tuple[list, str] | None:
    """(payload, fetched_at ISO) for a cached similar-artists lookup, or None."""
    with _conn() as c:
        row = c.execute(
            "SELECT payload_json, fetched_at FROM similar_cache WHERE mbid=?", (mbid,)
        ).fetchone()
    if not row:
        return None
    try:
        return json.loads(row["payload_json"]), row["fetched_at"]
    except ValueError:
        return None


def put_similar_cache(mbid: str, payload: list, fetched_at: str | None = None) -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO similar_cache (mbid, payload_json, fetched_at) VALUES (?, ?, ?) "
            "ON CONFLICT(mbid) DO UPDATE SET payload_json=excluded.payload_json, "
            "fetched_at=excluded.fetched_at",
            (mbid, json.dumps(payload), fetched_at or _now()),
        )


def get_user(username: str) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        return dict(row) if row else None


def get_user_by_id(user_id: int) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        return dict(row) if row else None


def list_users() -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT id, username, role, created_at FROM users ORDER BY created_at"
        ).fetchall()
        return [dict(r) for r in rows]


def usernames_by_id() -> dict[int, str]:
    """Map of user id -> username, for attributing requests."""
    with _conn() as c:
        return {r["id"]: r["username"] for r in c.execute("SELECT id, username FROM users")}


def create_user(username: str, password_hash: str, role: str) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO users (username, password_hash, role, created_at) VALUES (?,?,?,?)",
            (username, password_hash, role, now),
        )
        row = c.execute(
            "SELECT id, username, role, created_at FROM users WHERE id=?", (cur.lastrowid,)
        ).fetchone()
        return dict(row)


def delete_user(user_id: int) -> bool:
    with _conn() as c:
        cur = c.execute("DELETE FROM users WHERE id=?", (user_id,))
        return cur.rowcount > 0


def count_admins() -> int:
    with _conn() as c:
        return c.execute("SELECT COUNT(*) FROM users WHERE role='admin'").fetchone()[0]


def set_user_password(user_id: int, password_hash: str) -> None:
    with _conn() as c:
        c.execute("UPDATE users SET password_hash=? WHERE id=?", (password_hash, user_id))


def bump_token_version(user_id: int) -> None:
    """Invalidate every existing JWT for this user (e.g. after a password
    change). require_user checks the token's version against this value."""
    with _conn() as c:
        c.execute(
            "UPDATE users SET token_version = token_version + 1 WHERE id=?", (user_id,)
        )


def get_artist_image(mbid: str) -> tuple[str, str] | None:
    """(url or '', fetched_at ISO) for a cached artist-photo lookup, or None."""
    with _conn() as c:
        row = c.execute(
            "SELECT url, fetched_at FROM artist_image_cache WHERE mbid=?", (mbid,)
        ).fetchone()
    return (row["url"], row["fetched_at"]) if row else None


def put_artist_image(mbid: str, url: str | None) -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO artist_image_cache (mbid, url, fetched_at) VALUES (?, ?, ?) "
            "ON CONFLICT(mbid) DO UPDATE SET url=excluded.url, fetched_at=excluded.fetched_at",
            (mbid, url or "", _now()),
        )


def put_image_source(key: str, url: str) -> None:
    with _conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO image_sources (key, url, created_at) VALUES (?, ?, ?)",
            (key, url, _now()),
        )


def get_image_source(key: str) -> str | None:
    with _conn() as c:
        row = c.execute("SELECT url FROM image_sources WHERE key=?", (key,)).fetchone()
    return row["url"] if row else None
