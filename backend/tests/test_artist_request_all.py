"""Request a whole artist: scope filtering (library + metadata shapes), the
preview counts, skips, the batch + its options, includeFuture applied only
after the batch's albums have been processed, the legacy type:"artist" route,
and auth. Lidarr and the metadata server are stubbed — nothing real is called."""
import asyncio
import json

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException
from fastapi.testclient import TestClient

from app import auth, config, db, lidarr, main
from app.schemas import RequestAllIn, RequestIn


def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "ra.db"))
    monkeypatch.setattr(config, "APP_PASS_HASH", "")
    db.init()


class _User:
    id = 1
    username = "u1"
    role = "user"
    is_admin = False


# --- the two album shapes artist_albums() normalises -------------------------

def _lib_album(fid, atype="Album", secondary=None, files=0):
    return {
        "foreignAlbumId": fid, "title": f"T-{fid}", "albumType": atype,
        "secondaryTypes": secondary or [], "releaseDate": "2001-01-01T00:00:00Z",
        "artist": {"artistName": "Lib Artist", "foreignArtistId": "ar-lib"},
        "statistics": {"trackFileCount": files}, "images": [],
    }


LIB_ALBUMS = [
    _lib_album("studio1"),
    _lib_album("studio2", files=12),                 # already in the library
    _lib_album("live1", secondary=["Live"]),
    _lib_album("comp1", secondary=["Compilation"]),
    _lib_album("ep1", atype="EP"),
    _lib_album("single1", atype="Single"),
]

META_ID = "0b2c2b5e-6a3d-4f1e-9c11-2f6a8d1e7c42"   # non-library artist (an MBID)

META = {
    "artistname": "Meta Artist",
    "Albums": [
        {"Id": "m-studio", "Title": "Studio", "Type": "Album", "SecondaryTypes": [],
         "ReleaseStatuses": ["Official"], "ReleaseDate": "1999-01-01"},
        {"Id": "m-remix", "Title": "Remixes", "Type": "Album", "SecondaryTypes": ["Remix"],
         "ReleaseStatuses": ["Official"], "ReleaseDate": "2000-01-01"},
        {"Id": "m-ep", "Title": "EP", "Type": "EP", "SecondaryTypes": [],
         "ReleaseStatuses": ["Official"], "ReleaseDate": "2001-01-01"},
        {"Id": "m-sound", "Title": "OST", "Type": "Album", "SecondaryTypes": ["Soundtrack"],
         "ReleaseStatuses": ["Official"], "ReleaseDate": "2002-01-01"},
        {"Id": "m-single", "Title": "Single", "Type": "Single", "SecondaryTypes": [],
         "ReleaseStatuses": ["Official"], "ReleaseDate": "2003-01-01"},
        {"Id": "m-boot", "Title": "Bootleg", "Type": "Album", "SecondaryTypes": [],
         "ReleaseStatuses": ["Bootleg"], "ReleaseDate": "2004-01-01"},
    ],
}


def _mock_lidarr(monkeypatch, library: bool):
    """Stub Lidarr (+ the metadata server) with httpx.MockTransport."""
    calls: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body))
        path = request.url.path
        if request.url.host == "api.lidarr.audio":
            return httpx.Response(200, json=META)
        if path.endswith("/artist") and request.method == "GET":
            return httpx.Response(200, json=[{"id": 7, "foreignArtistId": "ar-lib"}]
                                  if library else [])
        if path.endswith("/album"):
            return httpx.Response(200, json=LIB_ALBUMS)
        if path.endswith("/artist/7") and request.method == "GET":
            return httpx.Response(200, json={"id": 7, "monitorNewItems": "none"})
        if path.endswith("/artist/7") and request.method == "PUT":
            return httpx.Response(200, json=body)
        return httpx.Response(404, json={})

    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient
    monkeypatch.setattr(lidarr, "_shared_client",
                        real(transport=transport, base_url="http://lidarr.test/api/v1"))
    monkeypatch.setattr(lidarr.httpx, "AsyncClient",
                        lambda *a, **kw: real(*a, transport=transport, **kw))
    return calls


def _ids(albums, scope):
    return sorted(a["foreignId"] for a in albums if main._in_scope(a, scope))


def test_scope_filtering_library_shape(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _mock_lidarr(monkeypatch, library=True)
    albums = asyncio.run(lidarr.artist_albums("ar-lib"))
    assert next(a for a in albums if a["foreignId"] == "live1")["secondaryTypes"] == ["Live"]
    assert _ids(albums, "studio") == ["studio1", "studio2"]
    assert _ids(albums, "albums_eps") == ["ep1", "studio1", "studio2"]
    assert _ids(albums, "everything") == sorted(a["foreignAlbumId"] for a in LIB_ALBUMS)


def test_scope_filtering_metadata_shape(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _mock_lidarr(monkeypatch, library=False)
    albums = asyncio.run(lidarr.artist_albums(META_ID))
    assert next(a for a in albums if a["foreignId"] == "m-remix")["secondaryTypes"] == ["Remix"]
    assert _ids(albums, "studio") == ["m-studio"]
    assert _ids(albums, "albums_eps") == ["m-ep", "m-studio"]
    # everything = what the artist page lists (official Album/EP/Single).
    assert _ids(albums, "everything") == ["m-ep", "m-remix", "m-single", "m-sound", "m-studio"]


def test_metadata_lookup_only_takes_an_mbid(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    calls = _mock_lidarr(monkeypatch, library=False)
    assert asyncio.run(lidarr.artist_albums("../../evil?x=1")) == []
    assert not any(path.startswith("/api/v0.4") for _m, path, _b in calls)


def test_secondary_names_tolerates_objects():
    assert lidarr._secondary_names([{"name": "Live"}, "Remix", None]) == ["Live", "Remix"]
    assert lidarr._secondary_names(None) == []


# --- preview --------------------------------------------------------------------

class _Req:
    client = type("C", (), {"host": "127.0.0.1"})()
    headers: dict = {}


def test_preview_counts(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _mock_lidarr(monkeypatch, library=True)
    db.upsert_request(type="album", foreign_id="ep1", title="EP", artist="Lib Artist",
                      image_url=None, lidarr_artist_id=None, lidarr_album_id=None,
                      status="pending", user_id=1)
    out = asyncio.run(main.request_all_preview(_Req(), "ar-lib", scope="albums_eps",
                                               _user=_User()))
    assert out["scope"] == "albums_eps"
    assert out["artist"] == "Lib Artist"
    assert (out["total"], out["alreadyInLibrary"], out["alreadyRequested"],
            out["toRequest"]) == (3, 1, 1, 1)
    assert out["titles"] == ["T-studio1"]
    assert out["scopes"] == {"studio": 1, "albums_eps": 1, "everything": 4}


# --- request-all ------------------------------------------------------------------

def _stub_process(monkeypatch, order: list, artist_id: int | None = 7):
    async def _fake(rid, type, foreign_id):
        order.append(("album", foreign_id))
        if artist_id:
            with db._conn() as c:
                c.execute("UPDATE requests SET lidarr_artist_id=? WHERE id=?", (artist_id, rid))

    async def _future(aid, value="all"):
        order.append(("future", aid, value))

    monkeypatch.setattr(main, "_process_request", _fake)
    monkeypatch.setattr(lidarr, "set_artist_monitor_new_items", _future)


async def _drain():
    while main._background_tasks:
        await asyncio.gather(*list(main._background_tasks))


def test_request_all_creates_batch_and_skips(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _mock_lidarr(monkeypatch, library=True)
    order: list = []
    _stub_process(monkeypatch, order)

    async def _run():
        out = await main.request_all("ar-lib", RequestAllIn(scope="studio"), _User())
        await _drain()
        return out

    out = asyncio.run(_run())
    assert out["requested"] == 1 and out["alreadyInLibrary"] == 1 and out["batchId"]
    batch = db.get_batch(out["batchId"])
    assert batch["kind"] == "artist" and batch["title"] == "Lib Artist"
    assert batch["total"] == 1
    assert json.loads(batch["options_json"]) == {
        "scope": "studio", "includeFuture": False, "artistForeignId": "ar-lib"}
    rows = [r for r in db.list_requests() if r["batch_id"] == out["batchId"]]
    assert [r["foreign_id"] for r in rows] == ["studio1"]
    assert order == [("album", "studio1")]            # no future-releases call

    # A second go finds nothing new: no batch, a clear message.
    again = asyncio.run(main.request_all("ar-lib", RequestAllIn(scope="studio"), _User()))
    assert again["batchId"] is None and again["requested"] == 0
    assert again["alreadyRequested"] == 1 and "Nothing new" in again["message"]


def test_include_future_applied_after_albums_only(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _mock_lidarr(monkeypatch, library=False)
    order: list = []
    _stub_process(monkeypatch, order)

    async def _run():
        out = await main.request_all(
            META_ID, RequestAllIn(scope="albums_eps", includeFuture=True), _User())
        assert ("future", 7, "all") not in order     # never during the request itself
        await _drain()
        return out

    out = asyncio.run(_run())
    assert out["requested"] == 2
    assert json.loads(db.get_batch(out["batchId"])["options_json"])["includeFuture"] is True
    # Albums first, then monitorNewItems="all" exactly once.
    assert [o[0] for o in order] == ["album", "album", "future"]
    assert order[-1] == ("future", 7, "all")


def test_include_future_skipped_when_no_album_reached_lidarr(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _mock_lidarr(monkeypatch, library=False)
    order: list = []
    _stub_process(monkeypatch, order, artist_id=None)

    async def _run():
        await main.request_all(META_ID, RequestAllIn(scope="studio", includeFuture=True),
                               _User())
        await _drain()

    asyncio.run(_run())
    assert order == [("album", "m-studio")]


def test_set_artist_monitor_new_items_puts_existing_artist(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    calls = _mock_lidarr(monkeypatch, library=True)
    asyncio.run(lidarr.set_artist_monitor_new_items(7, "all"))
    put = [c for c in calls if c[0] == "PUT"]
    assert put and put[0][1].endswith("/artist/7") and put[0][2]["monitorNewItems"] == "all"


# --- legacy type:"artist" ----------------------------------------------------------

def test_legacy_artist_request_fans_out_everything(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _mock_lidarr(monkeypatch, library=True)
    order: list = []
    _stub_process(monkeypatch, order)

    async def _run():
        out = await main.create_request(RequestIn(type="artist", foreignId="ar-lib"),
                                        BackgroundTasks(), _User())
        await _drain()
        return out

    out = asyncio.run(_run())
    assert out["type"] == "album" and out["batchKind"] == "artist"
    assert out["batchTitle"] == "Lib Artist"
    batch = db.get_batch(out["batchId"])
    opts = json.loads(batch["options_json"])
    assert opts["scope"] == "everything" and opts["includeFuture"] is False
    assert sorted(o[1] for o in order) == ["comp1", "ep1", "live1", "single1", "studio1"]

    # Everything already requested now → 409 with a message, not a bogus row.
    with pytest.raises(HTTPException) as e:
        asyncio.run(main.create_request(RequestIn(type="artist", foreignId="ar-lib"),
                                        BackgroundTasks(), _User()))
    assert e.value.status_code == 409


# --- auth ---------------------------------------------------------------------------

def test_endpoints_require_auth(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _mock_lidarr(monkeypatch, library=True)
    client = TestClient(main.app)
    assert client.get("/api/artist/ar-lib/request-all/preview").status_code == 401
    assert client.post("/api/artist/ar-lib/request-all", json={}).status_code == 401

    user = db.create_user("listener", "x", "user")
    hdr = {"Authorization": f"Bearer {auth.issue_token(user)}"}
    r = client.get("/api/artist/ar-lib/request-all/preview?scope=studio", headers=hdr)
    assert r.status_code == 200 and r.json()["toRequest"] == 1
    assert client.get("/api/artist/ar-lib/request-all/preview?scope=bogus",
                      headers=hdr).status_code == 422
    assert client.post("/api/artist/ar-lib/request-all", json={"scope": "nope"},
                       headers=hdr).status_code == 422


def test_library_artist_gets_metadata_releases_its_profile_hides(tmp_path, monkeypatch):
    """A library artist on an Album-only metadata profile: Lidarr lists only
    the album, so the metadata server's EP/single/etc. are merged in (without
    duplicating what Lidarr already lists) for the artist page + Request all."""
    _setup(tmp_path, monkeypatch)
    lib = [_lib_album("m-studio", files=10)]   # same id as META's studio album

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.lidarr.audio":
            return httpx.Response(200, json=META)
        if request.url.path.endswith("/artist"):
            return httpx.Response(200, json=[{"id": 7, "foreignArtistId": META_ID}])
        if request.url.path.endswith("/album"):
            return httpx.Response(200, json=lib)
        return httpx.Response(404, json={})

    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient
    monkeypatch.setattr(lidarr, "_shared_client",
                        real(transport=transport, base_url="http://lidarr.test/api/v1"))
    monkeypatch.setattr(lidarr.httpx, "AsyncClient",
                        lambda *a, **kw: real(*a, transport=transport, **kw))
    albums = asyncio.run(lidarr.artist_albums(META_ID))
    ids = [a["foreignId"] for a in albums]
    assert ids.count("m-studio") == 1
    assert next(a for a in albums if a["foreignId"] == "m-studio")["inLibrary"] is True
    assert _ids(albums, "albums_eps") == ["m-ep", "m-studio"]
    assert _ids(albums, "everything") == ["m-ep", "m-remix", "m-single", "m-sound", "m-studio"]
