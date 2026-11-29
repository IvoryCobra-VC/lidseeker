"""History + stats foundation: request_events timeline, available_at,
failure_reason, Clear fulfilled → hide, batches, the bulk enqueue helper, the
migration backfill, and the /api/stats, /history and /events endpoints."""
import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import HTTPException

from app import config, db, lidarr, main


def _setup(tmp_path, monkeypatch, name="hs.db"):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / name))
    monkeypatch.setattr(config, "APP_PASS_HASH", "")
    db.init()


class _User:
    def __init__(self, uid: int):
        self.id = uid
        self.username = f"u{uid}"
        self.role = "user"
        self.is_admin = False


class _Admin:
    id = 0
    username = "admin"
    role = "admin"
    is_admin = True


def _req(fid: str, owner: int | None = 1, status: str = "pending", artist: str = "Some Artist",
         **kw) -> dict:
    return db.upsert_request(
        type="album", foreign_id=fid, title=f"Album {fid}", artist=artist, image_url=None,
        lidarr_artist_id=None, lidarr_album_id=None, status=status, user_id=owner, **kw,
    )


def _set(rid: int, **cols) -> None:
    """Poke columns directly (backdating timestamps for the timing stats)."""
    with db._conn() as c:
        for k, v in cols.items():
            c.execute(f"UPDATE requests SET {k}=? WHERE id=?", (v, rid))


def _stub_lidarr(monkeypatch, live: str | None = None) -> None:
    async def _queue_index():
        return {}

    async def _status(album_id, artist_id):
        return live

    async def _pipeline(album_id, artist_id, artist, status, created_at, queue_index=None):
        return None

    monkeypatch.setattr(lidarr, "queue_index", _queue_index)
    monkeypatch.setattr(lidarr, "request_status", _status)
    monkeypatch.setattr(lidarr, "request_pipeline", _pipeline)


# --- events + available_at --------------------------------------------------

def test_status_writes_record_a_timeline(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    r = _req("a1")
    db.update_status(r["id"], "pending")          # repeat with no detail: not recorded
    db.update_status(r["id"], "downloading")
    db.update_status(r["id"], "available")
    events = db.request_events(r["id"])
    assert [e["status"] for e in events] == ["pending", "downloading", "available"]
    stamped = db.get_request(r["id"])["available_at"]
    assert stamped
    # available_at is the FIRST time it landed — a later flip doesn't move it.
    db.update_status(r["id"], "downloading")
    db.update_status(r["id"], "available")
    assert db.get_request(r["id"])["available_at"] == stamped


def test_error_and_give_up_set_failure_reason(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    r = _req("a2")
    db.set_request_error(
        r["id"], "Couldn't find this album in Lidarr to download — it may be a compilation."
    )
    row = db.get_request(r["id"])
    assert row["status"] == "error"
    assert row["error"].startswith("Couldn't find")        # full message kept
    assert row["failure_reason"] == "Couldn't find this album in Lidarr to download"
    assert db.request_events(r["id"])[-1]["detail"] == row["failure_reason"]
    # A retry back to pending clears the row's reason (the event history keeps it).
    db.update_status(r["id"], "pending")
    assert db.get_request(r["id"])["failure_reason"] is None


def test_short_reason():
    assert db.short_reason("Boom. More detail here") == "Boom"
    assert db.short_reason("") == "Unknown error"
    assert db.short_reason(None) == "Unknown error"
    assert len(db.short_reason("x" * 300)) == 80


def test_process_request_error_records_short_reason(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    r = _req("a3")

    async def _boom(foreign_id):
        req = httpx.Request("GET", "http://lidarr/api/v1/album")
        raise httpx.HTTPStatusError("bad", request=req, response=httpx.Response(500, request=req))

    monkeypatch.setattr(lidarr, "request_album", _boom)
    asyncio.run(main._process_request(r["id"], "album", "a3"))
    row = db.get_request(r["id"])
    assert row["status"] == "error"
    assert row["failure_reason"] == "Lidarr returned HTTP 500"


def test_failure_reason_helper():
    assert main._failure_reason(httpx.ConnectError("x")) == "Couldn't reach Lidarr"
    assert main._failure_reason(RuntimeError("")) == "RuntimeError"
    assert main._failure_reason(RuntimeError("Nope: details")) == "Nope"


def test_give_up_records_reason(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "SEARCH_GIVE_UP_ATTEMPTS", 2)
    r = _req("a4")
    db.bump_search_attempt(r["id"], 1)
    _set(r["id"], last_attempt_at=None)

    async def _pipeline(*a, **k):
        return {"stage": "searching", "failed": False}

    monkeypatch.setattr(lidarr, "request_pipeline", _pipeline)
    asyncio.run(main._track_search_attempts(db.get_request(r["id"])))
    row = db.get_request(r["id"])
    assert row["status"] == "failed"
    assert row["failure_reason"] == "No source found after 2 searches"


# --- Clear fulfilled hides --------------------------------------------------

def test_clear_available_hides_not_deletes(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    done = _req("h1", owner=1)
    db.update_status(done["id"], "available")
    other = _req("h2", owner=2)
    db.update_status(other["id"], "available")
    _req("h3", owner=1)

    out = asyncio.run(main.clear_available(user=_User(1)))
    assert "Cleared 1" in out["message"]
    assert db.get_request(done["id"])["hidden"] == 1          # still there
    assert db.get_request(other["id"])["hidden"] == 0         # not mine
    assert {r["foreign_id"] for r in db.list_requests()} == {"h2", "h3"}
    assert "h1" not in db.active_request_foreign_ids()

    rows, total = db.request_history(user_id=1)
    assert total == 2 and {r["foreign_id"] for r in rows} == {"h1", "h3"}

    # Re-requesting brings the cleared row back.
    _req("h1", owner=1)
    assert db.get_request(done["id"])["hidden"] == 0


def test_real_delete_still_deletes(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    r = _req("d1")
    asyncio.run(main.delete_request(r["id"], user=_Admin()))
    assert db.get_request(r["id"]) is None
    assert db.request_events(r["id"]) == []


# --- migration backfill -----------------------------------------------------

def test_migration_backfills_events_and_reasons(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL,
            foreign_id TEXT NOT NULL, title TEXT, artist TEXT, image_url TEXT,
            lidarr_artist_id INTEGER, lidarr_album_id INTEGER,
            status TEXT NOT NULL DEFAULT 'pending', error TEXT, created_at TEXT NOT NULL,
            UNIQUE(type, foreign_id));
        INSERT INTO requests (type, foreign_id, title, status, error, created_at) VALUES
            ('album', 'm1', 'One', 'available', NULL, '2026-01-02T10:00:00+00:00'),
            ('album', 'm2', 'Two', 'failed', NULL, '2026-02-03T10:00:00+00:00'),
            ('album', 'm3', 'Three', 'error', 'Lidarr exploded. Badly.', '2026-03-04T10:00:00+00:00');
    """)
    old.commit()
    old.close()
    monkeypatch.setattr(config, "DB_PATH", str(path))
    monkeypatch.setattr(config, "APP_PASS_HASH", "")
    db.init()
    db.init()   # idempotent: a second start doesn't double the backfill

    rows = {r["foreign_id"]: r for r in db.request_history()[0]}
    assert rows["m1"]["available_at"] is None          # old rows: no timing data
    assert rows["m1"]["hidden"] == 0 and rows["m1"]["batch_id"] is None
    assert rows["m2"]["failure_reason"] == "No source found"
    assert rows["m3"]["failure_reason"] == "Lidarr exploded"
    ev = db.request_events(rows["m3"]["id"])
    assert ev == [{"status": "error", "at": "2026-03-04T10:00:00+00:00",
                   "detail": "Lidarr exploded"}]
    assert len(db.request_events(rows["m1"]["id"])) == 1
    s = db.request_stats()
    assert s["medianHoursToAvailable"] is None         # excluded from timing
    assert {r["reason"] for r in s["failureReasons"]} == {"No source found", "Lidarr exploded"}


# --- stats ------------------------------------------------------------------

def test_stats_history_fields(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)
    for i, hours in enumerate([1, 2, 3, 10]):
        r = _req(f"s{i}", owner=1, artist="Alpha" if i < 3 else "Beta")
        db.update_status(r["id"], "available")
        _set(r["id"], created_at=(now - timedelta(hours=hours)).isoformat(),
             available_at=now.isoformat())
    f = _req("sf", owner=2, artist="Beta")
    db.update_status(f["id"], "failed", failure_reason="No source found after 5 searches")
    _req("sp", owner=2, artist="Gamma")
    db.delete_available(user_id=1)    # cleared rows still count in history stats

    s = db.request_stats()
    assert s["total"] == 2 and s["available"] == 0 and s["failed"] == 1 and s["pending"] == 1
    assert s["allTime"] == 6
    assert s["successRate"] == pytest.approx(4 / 5)
    assert s["medianHoursToAvailable"] == pytest.approx(2.5, abs=0.01)
    assert s["p90HoursToAvailable"] == pytest.approx(7.9, abs=0.01)
    assert len(s["byMonth"]) == 12
    assert s["byMonth"][-1]["month"] == now.strftime("%Y-%m")
    # Summed: a backdated row can fall in last month just after midnight on the 1st.
    assert sum(m["requested"] for m in s["byMonth"]) == 6
    assert sum(m["available"] for m in s["byMonth"]) == 4
    assert sum(m["failed"] for m in s["byMonth"]) == 1
    assert s["failureReasons"] == [{"reason": "No source found after 5 searches", "n": 1}]
    assert s["topArtists"][0] == {"artist": "Alpha", "n": 3}
    assert {u["username"]: u["requested"] for u in s["byUser"]} == {"unknown": 6}


def test_stats_endpoint_scoping(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    alice = db.create_user("alice", "h", "user")
    bob = db.create_user("bob", "h", "user")
    _req("x1", owner=alice["id"])
    r = _req("x2", owner=bob["id"])
    db.update_status(r["id"], "failed", failure_reason="Nope")

    mine = asyncio.run(main.stats(user=_User(alice["id"])))
    assert mine["allTime"] == 1 and mine["byUser"] is None
    assert mine["failureReasons"] == []
    everyone = asyncio.run(main.stats(user=_Admin()))
    assert everyone["allTime"] == 2
    assert {u["username"] for u in everyone["byUser"]} == {"alice", "bob"}
    # Backwards compatible: the original fields are all still there.
    for k in ("total", "available", "pending", "downloading", "failed"):
        assert k in everyone
    assert everyone["successRate"] == 0.0


def test_stats_empty_db(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    s = db.request_stats()
    assert s["total"] == 0 and s["successRate"] is None
    assert s["medianHoursToAvailable"] is None and len(s["byMonth"]) == 12


# --- history + events endpoints --------------------------------------------

def test_history_endpoint_filters_and_pages(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    for i in range(55):
        _req(f"p{i:02d}", owner=1, artist="Pager")
    e = _req("err", owner=1, artist="Oddball_%")
    db.set_request_error(e["id"], "boom")
    _req("theirs", owner=2)

    page1 = asyncio.run(main.request_history(status=None, q=None, page=1, user=_User(1)))
    assert page1["total"] == 56 and len(page1["items"]) == 50 and page1["pageSize"] == 50
    page2 = asyncio.run(main.request_history(status=None, q=None, page=2, user=_User(1)))
    assert len(page2["items"]) == 6
    failed = asyncio.run(main.request_history(status="failed", q=None, page=1, user=_User(1)))
    assert [i["foreignId"] for i in failed["items"]] == ["err"]
    assert failed["items"][0]["failureReason"] == "boom"
    # q is a literal substring match (no LIKE wildcards leaking through).
    odd = asyncio.run(main.request_history(status=None, q="_%", page=1, user=_User(1)))
    assert [i["foreignId"] for i in odd["items"]] == ["err"]
    admin = asyncio.run(main.request_history(status=None, q=None, page=1, user=_Admin()))
    assert admin["total"] == 57


def test_events_endpoint_ownership(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    r = _req("ev", owner=1)
    db.update_status(r["id"], "downloading")
    ev = asyncio.run(main.request_events(r["id"], user=_User(1)))
    assert [e["status"] for e in ev] == ["pending", "downloading"]
    with pytest.raises(HTTPException) as ei:
        asyncio.run(main.request_events(r["id"], user=_User(2)))
    assert ei.value.status_code == 403
    with pytest.raises(HTTPException) as ei:
        asyncio.run(main.request_events(9999, user=_Admin()))
    assert ei.value.status_code == 404


# --- batches + bulk enqueue -------------------------------------------------

def test_batch_helpers_and_progress(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    b = db.create_batch(kind="playlist", title="Road Trip", user_id=1, total=3,
                        source_url="https://example.invalid/p/1", options={"x": 1})
    assert db.get_batch(b["id"])["title"] == "Road Trip"
    assert db.list_batches(user_id=1)[0]["id"] == b["id"]
    assert db.list_batches(user_id=2) == []
    r1 = _req("b1", batch_id=b["id"])
    r2 = _req("b2", batch_id=b["id"])
    r3 = _req("b3", batch_id=b["id"])
    db.update_status(r1["id"], "available")
    db.update_status(r2["id"], "failed")
    db.delete_available()      # hidden rows still count toward the batch
    assert db.batch_progress([b["id"]]) == {
        b["id"]: {"total": 3, "available": 1, "failed": 1, "active": 1}
    }
    assert db.batch_progress([]) == {}
    # A plain (non-batch) re-request keeps the row in its batch.
    _req("b3")
    assert db.get_request(r3["id"])["batch_id"] == b["id"]


def test_requests_list_carries_batch_fields(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _stub_lidarr(monkeypatch)
    b = db.create_batch(kind="artist", title="Some Artist", user_id=1, total=2)
    r1 = _req("l1", batch_id=b["id"], release_foreign_id="rel-1")
    _req("l2", batch_id=b["id"])
    _req("solo")
    db.update_status(r1["id"], "available")

    out = {o["foreignId"]: o for o in asyncio.run(main.list_requests(user=_User(1)))}
    assert out["l1"]["batchId"] == b["id"]
    assert out["l1"]["batchKind"] == "artist" and out["l1"]["batchTitle"] == "Some Artist"
    assert (out["l1"]["batchReady"], out["l1"]["batchTotal"]) == (1, 2)
    assert out["l1"]["releaseForeignId"] == "rel-1"
    assert out["l1"]["availableAt"]
    assert out["solo"]["batchId"] is None and out["solo"]["batchTitle"] is None


def test_enqueue_albums_skips_and_runs_sequentially(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _req("already", owner=1)
    order: list[str] = []
    running = {"n": 0, "max": 0}

    async def _fake_process(rid, type, foreign_id):
        running["n"] += 1
        running["max"] = max(running["max"], running["n"])
        await asyncio.sleep(0.01)
        order.append(foreign_id)
        running["n"] -= 1

    monkeypatch.setattr(main, "_process_request", _fake_process)
    b = db.create_batch(kind="artist", title="Some Artist", user_id=1)
    albums = [
        {"foreignId": "e1", "title": "One", "artist": "Some Artist"},
        {"foreignId": "lib", "title": "Owned", "inLibrary": True},
        {"foreignId": "already", "title": "Dup"},
        {"foreignId": "e2", "title": "Two", "artist": "Some Artist"},
        {"foreignId": "e1", "title": "One again"},
        {"title": "no id"},
    ]

    async def _run():
        rows = await main._enqueue_albums(albums, _User(1), b["id"], release_ids={"e2": "r2"})
        await asyncio.gather(*list(main._background_tasks))
        return rows

    rows = asyncio.run(_run())
    assert [r["foreign_id"] for r in rows] == ["e1", "e2"]
    assert all(r["batch_id"] == b["id"] and r["status"] == "pending" for r in rows)
    assert rows[1]["release_foreign_id"] == "r2"
    assert order == ["e1", "e2"]
    assert running["max"] == 1          # one at a time


def test_enqueue_albums_nothing_to_do(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    rows = asyncio.run(main._enqueue_albums([{"foreignId": "x", "inLibrary": True}],
                                            _User(1), None))
    assert rows == []
