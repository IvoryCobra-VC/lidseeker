"""Native Lidarr blocklist retry: paging GET /blocklist, filtering by albumIds,
DELETE /blocklist/bulk on retry (both modes), the native-mode failed pipeline
flag, and the TTL-cached index shared by one /api/requests pass."""
import asyncio
import contextlib

import httpx
import pytest

from app import config, db, lidarr, main, slskd, soularr_cfg


class _Resp:
    def __init__(self, body=None, status=200):
        self._body = body
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            req = httpx.Request("GET", "http://lidarr.test")
            raise httpx.HTTPStatusError("boom", request=req,
                                        response=httpx.Response(self.status_code, request=req))

    def json(self):
        return self._body


class _FakeLidarr:
    """Serves /blocklist pages from `entries`; records every call."""

    def __init__(self, entries, fail=False):
        self.entries = entries
        self.fail = fail
        self.gets: list[tuple[str, dict]] = []
        self.deletes: list[tuple[str, dict]] = []
        self.other: list[str] = []

    async def get(self, path, params=None, **_):
        self.gets.append((path, dict(params or {})))
        if self.fail:
            raise httpx.ConnectError("down")
        if path != "/blocklist":
            self.other.append(path)
            return _Resp({})
        page, size = params["page"], params["pageSize"]
        chunk = self.entries[(page - 1) * size: page * size]
        return _Resp({"page": page, "pageSize": size,
                      "totalRecords": len(self.entries), "records": chunk})

    async def request(self, method, path, json=None, **_):
        assert method == "DELETE"
        self.deletes.append((path, json))
        return _Resp({})

    async def put(self, path, json=None, **_):
        self.other.append(path)
        return _Resp({})

    async def post(self, path, json=None, **_):
        self.other.append(path)
        return _Resp({"id": 1})


def _install(monkeypatch, fake):
    @contextlib.asynccontextmanager
    async def _fake_client():
        yield fake

    monkeypatch.setattr(lidarr, "_client", _fake_client)
    monkeypatch.setattr(lidarr, "_blocklist_cache", None)
    monkeypatch.setattr(lidarr, "_blocklist_inflight", None)


def _entries(n, album_for=lambda i: 7):
    return [{"id": 1000 + i, "albumIds": [album_for(i)], "artistId": 1,
             "sourceTitle": f"Rel {i}", "date": "2026-11-01T00:00:00Z",
             "message": "Rejected"} for i in range(n)]


# --- lidarr helpers ---------------------------------------------------------

def test_fetch_pages_through_whole_blocklist(monkeypatch):
    # 450 entries at pageSize 200 → 3 pages; odd entries belong to album 9.
    fake = _FakeLidarr(_entries(450, album_for=lambda i: 9 if i % 2 else 7))
    _install(monkeypatch, fake)
    idx = asyncio.run(lidarr._fetch_blocklist())
    assert [p["page"] for _, p in fake.gets] == [1, 2, 3]
    assert all(p["pageSize"] == 200 and p["sortKey"] == "date"
               and p["sortDirection"] == "descending" for _, p in fake.gets)
    assert len(idx[7]) == 225 and len(idx[9]) == 225
    assert 1001 in idx[9] and 1000 in idx[7]


def test_entry_with_several_albums_indexed_under_each(monkeypatch):
    fake = _FakeLidarr([{"id": 5, "albumIds": [1, 2]}, {"id": 6, "albumIds": []}])
    _install(monkeypatch, fake)
    idx = asyncio.run(lidarr._fetch_blocklist())
    assert idx == {1: [5], 2: [5]}


def test_clear_deletes_only_this_albums_entries(monkeypatch):
    entries = [{"id": 1, "albumIds": [7]}, {"id": 2, "albumIds": [8]},
               {"id": 3, "albumIds": [7, 8]}]
    fake = _FakeLidarr(entries)
    _install(monkeypatch, fake)
    assert asyncio.run(lidarr.clear_blocklist_for_album(7)) == 2
    assert fake.deletes == [("/blocklist/bulk", {"ids": [1, 3]})]


def test_clear_with_nothing_to_clear_sends_no_delete(monkeypatch):
    fake = _FakeLidarr([{"id": 1, "albumIds": [8]}])
    _install(monkeypatch, fake)
    assert asyncio.run(lidarr.clear_blocklist_for_album(7)) == 0
    assert fake.deletes == []
    # No album id at all → no HTTP whatsoever.
    assert asyncio.run(lidarr.clear_blocklist_for_album(None)) == 0
    assert len(fake.gets) == 1


def test_clear_invalidates_cached_index(monkeypatch):
    fake = _FakeLidarr([{"id": 1, "albumIds": [7]}])
    _install(monkeypatch, fake)
    assert asyncio.run(lidarr.blocklist_index()) == {7: [1]}
    asyncio.run(lidarr.clear_blocklist_for_album(7))
    assert lidarr._blocklist_cache is None


def test_index_is_ttl_cached_and_shared_by_concurrent_callers(monkeypatch):
    fake = _FakeLidarr([{"id": 1, "albumIds": [7]}])
    _install(monkeypatch, fake)

    async def _many():
        return await asyncio.gather(*(lidarr.blocklist_index() for _ in range(6)))

    results = asyncio.run(_many())
    assert all(r == {7: [1]} for r in results)
    asyncio.run(lidarr.blocklist_index())  # within TTL → cache
    assert len(fake.gets) == 1


def test_index_degrades_to_empty_on_upstream_error(monkeypatch):
    _install(monkeypatch, _FakeLidarr([], fail=True))
    assert asyncio.run(lidarr.blocklist_index()) == {}


# --- pipeline ---------------------------------------------------------------

def _stub_pipeline_deps(monkeypatch):
    async def _stats(album_id):
        return {"percentOfTracks": 0, "trackFileCount": 0, "trackCount": 10}

    async def _prog(artist):
        return None

    monkeypatch.setattr(lidarr, "_album_stats", _stats)
    monkeypatch.setattr(slskd, "artist_progress", _prog)


def test_native_blocklisted_album_flags_failed(monkeypatch):
    monkeypatch.setattr(config, "SOULARR_ENABLED", False)
    _stub_pipeline_deps(monkeypatch)
    _install(monkeypatch, _FakeLidarr([{"id": 1, "albumIds": [7]}]))
    p = asyncio.run(lidarr.request_pipeline(7, 1, "A", "pending", None, queue_index={}))
    assert p["failed"] is True
    assert p["stage"] == "searching"
    assert "rejected" in p["detail"]
    # A different album isn't affected.
    p2 = asyncio.run(lidarr.request_pipeline(8, 1, "A", "pending", None, queue_index={}))
    assert p2["failed"] is False


def test_blocklisted_but_in_queue_is_not_failed(monkeypatch):
    monkeypatch.setattr(config, "SOULARR_ENABLED", False)
    _stub_pipeline_deps(monkeypatch)
    _install(monkeypatch, _FakeLidarr([{"id": 1, "albumIds": [7]}]))
    p = asyncio.run(lidarr.request_pipeline(7, 1, "A", "pending", None,
                                            queue_index={7: "downloading"}))
    assert p["failed"] is False
    assert p["stage"] == "downloading"


def test_soularr_mode_ignores_lidarr_blocklist_in_pipeline(monkeypatch):
    monkeypatch.setattr(config, "SOULARR_ENABLED", True)
    monkeypatch.setattr(soularr_cfg, "is_denylisted", lambda _aid: False)
    _stub_pipeline_deps(monkeypatch)
    fake = _FakeLidarr([{"id": 1, "albumIds": [7]}])
    _install(monkeypatch, fake)
    p = asyncio.run(lidarr.request_pipeline(7, 1, "A", "pending", None, queue_index={}))
    assert p["failed"] is False
    assert fake.gets == []


# --- endpoints --------------------------------------------------------------

class _Admin:
    id = 1
    username = "admin"
    role = "admin"
    is_admin = True


class _BG:
    def add_task(self, *a, **k):
        pass


def _setup_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "bl.db"))
    monkeypatch.setattr(config, "APP_PASS_HASH", "")
    db.init()


def _seed(fid, album_id, status="pending"):
    return db.upsert_request(
        type="album", foreign_id=fid, title=f"Album {fid}", artist="A", image_url=None,
        lidarr_artist_id=1, lidarr_album_id=album_id, status=status, user_id=1,
    )


def test_list_requests_fetches_blocklist_once_and_flags_row(tmp_path, monkeypatch):
    _setup_db(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "SOULARR_ENABLED", False)
    _stub_pipeline_deps(monkeypatch)
    for i in range(5):
        _seed(f"f{i}", 100 + i)
    fake = _FakeLidarr([{"id": 9, "albumIds": [102]}])
    _install(monkeypatch, fake)

    async def _queue_index():
        return {}

    async def _status(album_id, artist_id):
        return "pending"

    monkeypatch.setattr(lidarr, "queue_index", _queue_index)
    monkeypatch.setattr(lidarr, "request_status", _status)

    out = asyncio.run(main.list_requests(user=_Admin()))
    assert len(out) == 5
    assert len([g for g in fake.gets if g[0] == "/blocklist"]) == 1
    failed = {r["foreignId"] for r in out if r["pipeline"]["failed"]}
    assert failed == {"f2"}
    # Mirrors the Soularr denylist branch: flag only, status unchanged.
    assert all(r["status"] == "pending" for r in out)


@pytest.mark.parametrize("soularr", [False, True])
def test_retry_clears_blocklist_in_both_modes(tmp_path, monkeypatch, soularr):
    _setup_db(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "SOULARR_ENABLED", soularr)
    denylist_cleared = []
    monkeypatch.setattr(soularr_cfg, "clear_denylist_entry",
                        lambda aid: denylist_cleared.append(aid) or False)

    async def _noop(*a, **k):
        return None

    import app.soularr_ctl as soularr_ctl
    monkeypatch.setattr(soularr_ctl, "trigger_run", _noop)
    monkeypatch.setattr(lidarr, "set_album_monitored", _noop)
    monkeypatch.setattr(lidarr, "set_artist_monitored", _noop)
    searched = []

    async def _search(ids):
        searched.append(ids)

    monkeypatch.setattr(lidarr, "album_search", _search)
    fake = _FakeLidarr([{"id": 11, "albumIds": [7]}, {"id": 12, "albumIds": [7]},
                        {"id": 13, "albumIds": [8]}])
    _install(monkeypatch, fake)
    row = _seed("r1", 7, status="pending")

    res = asyncio.run(main.retry_request(row["id"], background=_BG(), user=_Admin()))
    assert fake.deletes == [("/blocklist/bulk", {"ids": [11, 12]})]
    assert res["message"] == "Cleared 2 rejected downloads — searching again."
    assert denylist_cleared == [7]
    assert searched == [[7]]


def test_retry_with_nothing_blocklisted_keeps_plain_message(tmp_path, monkeypatch):
    _setup_db(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "SOULARR_ENABLED", False)

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(lidarr, "set_album_monitored", _noop)
    monkeypatch.setattr(lidarr, "set_artist_monitored", _noop)
    monkeypatch.setattr(lidarr, "album_search", _noop)
    fake = _FakeLidarr([])
    _install(monkeypatch, fake)
    row = _seed("r2", 7)
    res = asyncio.run(main.retry_request(row["id"], background=_BG(), user=_Admin()))
    assert fake.deletes == []
    assert res["message"] == "Retrying — searching again now."


def test_retry_still_searches_when_blocklist_unreachable(tmp_path, monkeypatch):
    _setup_db(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "SOULARR_ENABLED", False)
    searched = []

    async def _noop(*a, **k):
        return None

    async def _search(ids):
        searched.append(ids)

    monkeypatch.setattr(lidarr, "set_album_monitored", _noop)
    monkeypatch.setattr(lidarr, "set_artist_monitored", _noop)
    monkeypatch.setattr(lidarr, "album_search", _search)
    _install(monkeypatch, _FakeLidarr([], fail=True))
    row = _seed("r3", 7)
    res = asyncio.run(main.retry_request(row["id"], background=_BG(), user=_Admin()))
    assert res["ok"] is True
    assert searched == [[7]]
