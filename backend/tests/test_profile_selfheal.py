"""Metadata-profile self-heal: a requested single / EP / live album that the
artist's metadata profile filters out gets the artist moved onto an all-types
profile — and NONE of the extra albums that appear end up monitored.

Lidarr is replaced by a small in-memory fake behind httpx.MockTransport, so
the real request/response code paths run end to end."""
import asyncio
import contextlib
import copy
import json

import httpx
import pytest

from app import config, lidarr

PRIMARY = ["Album", "EP", "Single", "Broadcast", "Other"]
SECONDARY = ["Studio", "Compilation", "Soundtrack", "Spokenword", "Interview",
             "Audiobook", "Live", "Remix", "DJ-mix", "Mixtape/Street", "Demo"]
STATUSES = ["Official", "Promotion", "Bootleg", "Pseudo-Release"]


def _profile(pid, name, primary, secondary, statuses=("Official",)):
    return {
        "id": pid,
        "name": name,
        "primaryAlbumTypes": [
            {"albumType": {"id": i, "name": n}, "allowed": n in primary}
            for i, n in enumerate(PRIMARY)
        ],
        "secondaryAlbumTypes": [
            {"albumType": {"id": i, "name": n}, "allowed": n in secondary}
            for i, n in enumerate(SECONDARY)
        ],
        "releaseStatuses": [
            {"releaseStatus": {"id": i, "name": n}, "allowed": n in statuses}
            for i, n in enumerate(STATUSES)
        ],
    }


ARTIST_MBID = "artist-1"
# The artist's full discography as MusicBrainz knows it.
DISCOGRAPHY = [
    {"foreignAlbumId": "rg-album-1", "title": "LP One", "albumType": "Album", "secondaryTypes": []},
    {"foreignAlbumId": "rg-album-2", "title": "LP Two", "albumType": "Album", "secondaryTypes": []},
    {"foreignAlbumId": "rg-single-1", "title": "Hit", "albumType": "Single", "secondaryTypes": []},
    {"foreignAlbumId": "rg-single-2", "title": "B-side", "albumType": "Single", "secondaryTypes": []},
    {"foreignAlbumId": "rg-ep-1", "title": "Little EP", "albumType": "EP", "secondaryTypes": []},
    {"foreignAlbumId": "rg-live-1", "title": "Live At X", "albumType": "Album", "secondaryTypes": ["Live"]},
]


class FakeLidarr:
    def __init__(self, profiles, artist=None):
        self.profiles = {p["id"]: copy.deepcopy(p) for p in profiles}
        self.artists: dict[int, dict] = {}
        self.albums: dict[int, dict] = {}
        self.next_album = 100
        self.calls: list[tuple[str, str]] = []
        self.artist_puts: list[dict] = []
        if artist:
            self.artists[artist["id"]] = artist
            self._materialise(artist["id"], new_monitored=False)

    # -- model ------------------------------------------------------------
    def _allowed(self, artist, rg):
        prof = self.profiles[artist["metadataProfileId"]]
        return lidarr.profile_allows(prof, rg["albumType"], rg["secondaryTypes"])

    def _materialise(self, artist_id, new_monitored):
        artist = self.artists[artist_id]
        have = {a["foreignAlbumId"] for a in self.albums.values() if a["artistId"] == artist_id}
        for rg in DISCOGRAPHY:
            if rg["foreignAlbumId"] in have or not self._allowed(artist, rg):
                continue
            aid = self.next_album
            self.next_album += 1
            self.albums[aid] = {"id": aid, "artistId": artist_id, "monitored": new_monitored,
                                "statistics": {"trackCount": 10, "trackFileCount": 0}, **rg}

    def refresh(self, artist_id):
        artist = self.artists[artist_id]
        self._materialise(artist_id, new_monitored=artist.get("monitorNewItems") == "all")

    def monitored(self, artist_id=1):
        return sorted(a["foreignAlbumId"] for a in self.albums.values()
                      if a["artistId"] == artist_id and a["monitored"])

    # -- HTTP ---------------------------------------------------------------
    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path.removeprefix("/api/v1")
        m = req.method
        self.calls.append((m, path))
        body = json.loads(req.content) if req.content else None

        def ok(data):
            return httpx.Response(200, json=data)

        if path == "/album/lookup":
            fid = req.url.params["term"].removeprefix("lidarr:")
            rg = next(r for r in DISCOGRAPHY if r["foreignAlbumId"] == fid)
            return ok([{**rg, "images": [],
                        "artist": {"foreignArtistId": ARTIST_MBID, "artistName": "Band"}}])
        if path == "/metadataprofile/schema":
            return ok(_profile(0, "", PRIMARY, [], statuses=()))
        if path == "/metadataprofile" and m == "GET":
            return ok(list(self.profiles.values()))
        if path == "/metadataprofile" and m == "POST":
            pid = max(self.profiles) + 1
            self.profiles[pid] = {**body, "id": pid}
            return ok(self.profiles[pid])
        if path.startswith("/metadataprofile/") and m == "PUT":
            pid = int(path.rsplit("/", 1)[1])
            self.profiles[pid] = body
            return ok(body)
        if path == "/artist" and m == "GET":
            return ok(list(self.artists.values()))
        if path == "/artist" and m == "POST":
            aid = 1
            self.artists[aid] = {"id": aid, "foreignArtistId": body["foreignArtistId"],
                                 "metadataProfileId": body["metadataProfileId"],
                                 "monitorNewItems": body["monitorNewItems"],
                                 "monitored": body["monitored"]}
            self._materialise(aid, new_monitored=body["addOptions"]["monitor"] == "all")
            return ok(self.artists[aid])
        if path.startswith("/artist/"):
            aid = int(path.rsplit("/", 1)[1])
            if m == "PUT":
                self.artist_puts.append(copy.deepcopy(body))
                self.artists[aid] = body
            return ok(self.artists[aid])
        if path == "/album" and m == "GET":
            aid = int(req.url.params["artistId"])
            return ok([a for a in self.albums.values() if a["artistId"] == aid])
        if path == "/album/monitor":
            for i in body["albumIds"]:
                self.albums[i]["monitored"] = body["monitored"]
            return ok({})
        if path.startswith("/album/"):
            return ok(self.albums[int(path.rsplit("/", 1)[1])])
        if path == "/command" and m == "POST":
            if body["name"] == "RefreshArtist":
                self.refresh(body["artistId"])
            return ok({"id": 7})
        if path.startswith("/command/"):
            return ok({"status": "completed"})
        raise AssertionError(f"unexpected Lidarr call {m} {path}")


RESTRICTIVE = _profile(1, "Standard", ["Album"], ["Studio"])
WIDE = _profile(2, "Everything", PRIMARY, SECONDARY)


def _artist(profile_id=1, new_items="all"):
    return {"id": 1, "foreignArtistId": ARTIST_MBID, "metadataProfileId": profile_id,
            "monitorNewItems": new_items, "monitored": True}


@pytest.fixture
def run(monkeypatch):
    """Wire lidarr.py to a FakeLidarr and return a runner for request_album."""
    real_sleep = asyncio.sleep

    async def fast_sleep(_delay, *a, **k):
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(lidarr, "_all_types_profile_id", None)
    monkeypatch.setattr(lidarr, "_artist_locks", {})
    monkeypatch.setattr(config, "TRIGGER_ALBUM_SEARCH", False)
    monkeypatch.setattr(config, "METADATA_PROFILE_ID", 1)
    monkeypatch.setattr(config, "AUTO_FIX_METADATA_PROFILE", True)
    lidarr._album_cache.clear()

    def _run(fake, foreign_album_id):
        @contextlib.asynccontextmanager
        async def _client():
            async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler),
                                         base_url="http://lidarr/api/v1") as c:
                yield c

        monkeypatch.setattr(lidarr, "_client", _client)
        return asyncio.run(lidarr.request_album(foreign_album_id))

    yield _run
    lidarr._album_cache.clear()


def test_profile_allows():
    assert lidarr.profile_allows(RESTRICTIVE, "Album", [])
    assert not lidarr.profile_allows(RESTRICTIVE, "Single", [])
    assert not lidarr.profile_allows(RESTRICTIVE, "Album", ["Live"])
    assert lidarr.profile_allows(WIDE, "Single", ["Live", "Remix"])
    assert not lidarr.profile_allows(_profile(3, "x", ["Album"], ["Live"]), "Album", [])


def test_profile_already_ok_no_switch(run):
    fake = FakeLidarr([RESTRICTIVE], artist=_artist())
    res = run(fake, "rg-album-2")
    assert res["lidarr_album_id"] is not None
    assert fake.artists[1]["metadataProfileId"] == 1
    assert not any(p == "/metadataprofile/schema" for _, p in fake.calls)
    assert fake.monitored() == ["rg-album-2"]


def test_restrictive_profile_switches_and_only_requested_is_monitored(run):
    # monitorNewItems="all" is the dangerous case: without the guard the
    # refresh would monitor every single, EP and live album that appears.
    fake = FakeLidarr([RESTRICTIVE, WIDE], artist=_artist(new_items="all"))
    fake.albums[100]["monitored"] = True   # a previously-wanted album stays wanted
    res = run(fake, "rg-single-1")

    assert res["lidarr_album_id"] is not None
    assert "missing_reason" not in res
    artist = fake.artists[1]
    assert artist["metadataProfileId"] == 2          # reused the existing wide profile
    assert artist["monitorNewItems"] == "all"        # restored afterwards
    # The switch PUT itself set monitorNewItems to none during the refresh.
    switch = next(p for p in fake.artist_puts if p["metadataProfileId"] == 2)
    assert switch["monitorNewItems"] == "none"
    # Everything new appeared, but only the requested single is monitored.
    present = {a["foreignAlbumId"] for a in fake.albums.values()}
    assert {"rg-single-2", "rg-ep-1", "rg-live-1"} <= present
    assert fake.monitored() == ["rg-album-1", "rg-single-1"]
    assert len(fake.profiles) == 2                   # nothing created


def test_profile_created_when_none_allows_everything(run):
    fake = FakeLidarr([RESTRICTIVE], artist=_artist(new_items="none"))
    res = run(fake, "rg-live-1")

    assert res["lidarr_album_id"] is not None
    assert len(fake.profiles) == 2
    created = fake.profiles[2]
    assert created["name"] == lidarr.ALL_TYPES_PROFILE_NAME
    assert all(t["allowed"] for t in created["primaryAlbumTypes"])
    assert all(t["allowed"] for t in created["secondaryAlbumTypes"])
    # Release statuses kept as the base profile had them (Official only).
    assert [s["releaseStatus"]["name"] for s in created["releaseStatuses"] if s["allowed"]] == ["Official"]
    assert fake.artists[1]["metadataProfileId"] == 2
    assert fake.artists[1]["monitorNewItems"] == "none"
    assert fake.monitored() == ["rg-live-1"]


def test_new_artist_added_on_all_types_profile(run):
    fake = FakeLidarr([RESTRICTIVE, WIDE])
    res = run(fake, "rg-ep-1")

    assert res["lidarr_album_id"] is not None
    assert fake.artists[1]["metadataProfileId"] == 2
    assert fake.artists[1]["monitorNewItems"] == "none"
    assert fake.monitored() == ["rg-ep-1"]
    # No refresh-dance PUT needed for a brand-new artist.
    assert not any(p.get("metadataProfileId") == 2 and p.get("monitorNewItems") == "none"
                   for p in fake.artist_puts)


def test_new_artist_stays_on_default_when_allowed(run):
    fake = FakeLidarr([RESTRICTIVE, WIDE])
    run(fake, "rg-album-1")
    assert fake.artists[1]["metadataProfileId"] == 1


def test_auto_fix_off_keeps_old_behaviour(run, monkeypatch):
    monkeypatch.setattr(config, "AUTO_FIX_METADATA_PROFILE", False)
    fake = FakeLidarr([RESTRICTIVE], artist=_artist())
    res = run(fake, "rg-single-1")

    assert res["lidarr_album_id"] is None
    assert "metadata profile" in res["missing_reason"]
    assert fake.artists[1]["metadataProfileId"] == 1
    assert len(fake.profiles) == 1
    assert not any(p == "/metadataprofile/schema" for _, p in fake.calls)
    assert fake.monitored() == []


def test_auto_fix_off_new_artist_uses_default_profile(run, monkeypatch):
    monkeypatch.setattr(config, "AUTO_FIX_METADATA_PROFILE", False)
    fake = FakeLidarr([RESTRICTIVE, WIDE])
    res = run(fake, "rg-single-1")
    assert res["lidarr_album_id"] is None
    assert fake.artists[1]["metadataProfileId"] == 1


def test_still_missing_after_switch_names_compilation(run):
    # Already on the all-types profile but the album isn't under this artist.
    fake = FakeLidarr([RESTRICTIVE, WIDE], artist=_artist(profile_id=2))
    del fake.albums[next(i for i, a in fake.albums.items() if a["foreignAlbumId"] == "rg-single-1")]
    DISCOGRAPHY_BACKUP = list(DISCOGRAPHY)
    try:
        DISCOGRAPHY[:] = [r for r in DISCOGRAPHY if r["foreignAlbumId"] != "rg-single-1"]
        DISCOGRAPHY.append({"foreignAlbumId": "rg-single-1", "title": "Hit",
                            "albumType": "Single", "secondaryTypes": [], "_hidden": True})
        fake._allowed = lambda artist, rg: not rg.get("_hidden")
        res = run(fake, "rg-single-1")
    finally:
        DISCOGRAPHY[:] = DISCOGRAPHY_BACKUP
    assert res["lidarr_album_id"] is None
    assert "compilation" in res["missing_reason"]
