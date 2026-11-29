"""Playlist import: parsers, URL detection, Spotify (token + pagination) and
ListenBrainz (JSPF) fetching, dedupe to albums, the job lifecycle + ownership,
and confirm → batch. Every outside call is stubbed."""
import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException

from app import config, db, lidarr, main, playlists
from app.schemas import ImportConfirmIn, ImportPreviewIn


def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "pl.db"))
    monkeypatch.setattr(config, "APP_PASS_HASH", "")
    db.init()
    playlists._jobs.clear()
    monkeypatch.setattr(playlists, "mb_throttle", playlists._Throttle(0))


class _User:
    def __init__(self, uid: int):
        self.id = uid
        self.username = f"u{uid}"
        self.role = "user"
        self.is_admin = False


def _transport(monkeypatch, handler):
    monkeypatch.setattr(playlists, "_transport", httpx.MockTransport(handler))


# --- detection ----------------------------------------------------------------

@pytest.mark.parametrize("url,kind,typ,sid", [
    ("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M", "spotify", "playlist",
     "37i9dQZF1DXcBWIGoYBM5M"),
    ("https://open.spotify.com/intl-de/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc", "spotify",
     "playlist", "37i9dQZF1DXcBWIGoYBM5M"),
    ("https://open.spotify.com/intl-pt-br/album/4aawyAB9vmqN3uQ7FjRGTy", "spotify", "album",
     "4aawyAB9vmqN3uQ7FjRGTy"),
    ("spotify:album:4aawyAB9vmqN3uQ7FjRGTy", "spotify", "album", "4aawyAB9vmqN3uQ7FjRGTy"),
    ("spotify:track:11dFghVXANMlKmJXsNCbNl", "spotify", "track", "11dFghVXANMlKmJXsNCbNl"),
])
def test_detect_spotify(url, kind, typ, sid):
    assert playlists.detect_source(url) == {"kind": kind, "type": typ, "id": sid}


def test_detect_listenbrainz_csv_text_and_bad_links():
    mbid = "4d9b5c84-1b3e-4bd5-a6a2-3d6c0b1a2f11"
    assert playlists.detect_source(f"https://listenbrainz.org/playlist/{mbid}/") == {
        "kind": "listenbrainz", "id": mbid}
    assert playlists.detect_source('"Track Name","Artist Name(s)","Album Name"\n"a","b","c"') \
        == {"kind": "csv"}
    assert playlists.detect_source("Radiohead - Airbag") == {"kind": "text"}
    with pytest.raises(playlists.ImportSourceError):
        playlists.detect_source("https://music.youtube.com/playlist?list=PL123")


# --- text + CSV parsing ---------------------------------------------------------

def test_parse_text_formats_and_junk():
    text = "\n".join([
        "Radiohead - Airbag",
        "Daft Punk – Discovery",              # en dash, album
        "Jay-Z — Encore",                     # em dash; hyphenated artist stays whole
        "1. Blur - Song 2",                   # numbered
        "• Pulp - Common People",             # bulleted
        "Wonderwall by Oasis",                # "by" form
        "# a comment",
        "",
        "just some junk",
        " - no artist",
    ])
    items, junk = playlists.parse_text(text)
    pairs = [(i["artist"], i["title"]) for i in items]
    assert pairs == [
        ("Radiohead", "Airbag"), ("Daft Punk", "Discovery"), ("Jay-Z", "Encore"),
        ("Blur", "Song 2"), ("Pulp", "Common People"), ("Oasis", "Wonderwall"),
    ]
    assert junk == ["just some junk", "- no artist"]
    # "by" splits on the last occurrence; whitespace runs are collapsed (and stay fast).
    items, _ = playlists.parse_text("Stand by Me by Ben E. King\nA" + " " * 50_000 + "- B")
    assert [(i["artist"], i["title"]) for i in items] == [("Ben E. King", "Stand by Me"),
                                                          ("A", "B")]


def test_error_codes_map_to_fixed_messages():
    e = playlists.ImportSourceError("lb_404")
    assert str(e) == playlists.MESSAGES["lb_404"] and e.code == "lb_404"
    assert str(playlists.ImportSourceError("nope")) == playlists.GENERIC_ERROR
    with pytest.raises(playlists.ImportSourceError):
        asyncio.run(playlists.fetch_listenbrainz("../../admin"))


def test_parse_csv_exportify():
    text = (
        '﻿"Track URI","Track Name","Artist Name(s)","Album Name","ISRC"\n'
        '"spotify:track:1","Airbag","Radiohead","OK Computer","gbayk9700001"\n'
        '"spotify:track:2","Get Lucky","Daft Punk,Pharrell Williams","Random Access Memories",""\n'
        '"spotify:track:3","","","",""\n'
        "\n"
    )
    items, junk = playlists.parse_csv(text)
    assert [(i["artist"], i["track"], i["album"]) for i in items] == [
        ("Radiohead", "Airbag", "OK Computer"),
        ("Daft Punk", "Get Lucky", "Random Access Memories"),
    ]
    assert items[0]["isrc"] == "GBAYK9700001" and "isrc" not in items[1]
    assert len(junk) == 1


def test_parse_csv_simple_and_album_only():
    items, _ = playlists.parse_csv("artist,album\nBjörk,Homogenic\n")
    assert items == [{"artist": "Björk", "album": "Homogenic", "line": "Björk - Homogenic"}]
    with pytest.raises(playlists.ImportSourceError):
        playlists.parse_csv("foo,bar\n1,2\n")


def test_parse_source_limits():
    with pytest.raises(playlists.ImportSourceError):
        asyncio.run(playlists.parse_source("   "))
    lines = "\n".join(f"Artist {i} - Song {i}" for i in range(playlists.MAX_TRACKS + 20))
    out = asyncio.run(playlists.parse_source(lines))
    assert len(out["items"]) == playlists.MAX_TRACKS
    assert out["totalTracks"] == playlists.MAX_TRACKS + 20
    assert out["source"] == "text"


# --- Spotify ---------------------------------------------------------------------

def _sp_track(i, album="Album A", artist="Artist A"):
    return {"track": {"type": "track", "name": f"Song {i}", "artists": [{"name": artist}],
                      "album": {"name": album, "artists": [{"name": artist}]},
                      "external_ids": {"isrc": f"usx{i:09d}"}}}


def test_spotify_token_and_pagination(monkeypatch):
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_ID", "cid")
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_SECRET", "secret")
    monkeypatch.setattr(playlists, "_spotify_token", {"token": None, "expires": 0.0})
    calls = {"token": 0, "pages": 0}

    def handler(req: httpx.Request):
        if req.url.host == "accounts.spotify.com":
            calls["token"] += 1
            assert req.headers["authorization"].startswith("Basic ")
            assert b"grant_type=client_credentials" in req.content
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        assert req.headers["authorization"] == "Bearer tok"
        path = req.url.path
        if path == "/v1/playlists/PLAYLISTID123":
            return httpx.Response(200, json={"name": "Road Trip", "tracks": {"total": 3}})
        if path == "/v1/playlists/PLAYLISTID123/tracks":
            calls["pages"] += 1
            if req.url.params.get("offset") == "0":
                return httpx.Response(200, json={
                    "items": [_sp_track(1), {"track": None},
                              {"track": {"type": "episode", "name": "Pod"}}],
                    "next": "https://api.spotify.com/v1/playlists/PLAYLISTID123/tracks?offset=100&limit=100",
                    "total": 4})
            return httpx.Response(200, json={"items": [_sp_track(2), _sp_track(3, "B", "Artist B")],
                                             "next": None, "total": 4})
        return httpx.Response(404)

    _transport(monkeypatch, handler)
    title, items, total = asyncio.run(playlists.fetch_spotify("playlist", "PLAYLISTID123"))
    assert title == "Road Trip" and total == 4
    assert [i["track"] for i in items] == ["Song 1", "Song 2", "Song 3"]
    assert items[2]["album"] == "B" and items[0]["isrc"] == "USX000000001"
    assert calls == {"token": 1, "pages": 2}
    # Token is cached for the next call.
    asyncio.run(playlists.fetch_spotify("playlist", "PLAYLISTID123"))
    assert calls["token"] == 1


def test_spotify_album_and_errors(monkeypatch):
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_ID", "")
    with pytest.raises(playlists.ImportSourceError):
        asyncio.run(playlists.fetch_spotify("album", "x"))
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_ID", "cid")
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_SECRET", "secret")
    monkeypatch.setattr(playlists, "_spotify_token", {"token": None, "expires": 0.0})

    def handler(req):
        if req.url.host == "accounts.spotify.com":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if req.url.path == "/v1/albums/ALBUMID1234":
            return httpx.Response(200, json={"name": "OK Computer",
                                             "artists": [{"name": "Radiohead"}],
                                             "tracks": {"total": 12}})
        return httpx.Response(404)

    _transport(monkeypatch, handler)
    title, items, total = asyncio.run(playlists.fetch_spotify("album", "ALBUMID1234"))
    assert (title, total) == ("OK Computer", 12)
    assert items[0]["album"] == "OK Computer" and items[0]["tracks"] == 12
    with pytest.raises(playlists.ImportSourceError, match="editorial"):
        asyncio.run(playlists.fetch_spotify("playlist", "MISSING1234"))


def test_sources_endpoint(monkeypatch):
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_ID", "")
    assert asyncio.run(main.import_sources(_user=_User(1)))["spotify"] is False
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_ID", "a")
    monkeypatch.setattr(config, "SPOTIFY_CLIENT_SECRET", "b")
    assert asyncio.run(main.import_sources(_user=_User(1)))["spotify"] is True


# --- ListenBrainz -------------------------------------------------------------------

def test_listenbrainz_jspf(monkeypatch):
    mbid = "4d9b5c84-1b3e-4bd5-a6a2-3d6c0b1a2f11"
    rec = "8f3471b5-7e6a-48da-86a9-c1c07a0f47ae"
    jspf = {"playlist": {"title": "Weekly Jams", "track": [
        {"title": "Airbag", "creator": "Radiohead",
         "identifier": [f"https://musicbrainz.org/recording/{rec}"]},
        {"title": "Loose", "creator": "Somebody", "identifier": "https://example.org/x"},
        {"title": "", "creator": ""},
    ]}}

    def handler(req):
        assert req.url.host == "api.listenbrainz.org"
        assert req.url.path == f"/1/playlist/{mbid}"
        assert "lidseeker" in req.headers["user-agent"]
        return httpx.Response(200, json=jspf)

    _transport(monkeypatch, handler)
    title, items, total = asyncio.run(playlists.fetch_listenbrainz(mbid))
    assert (title, total) == ("Weekly Jams", 2)
    assert items[0]["mbid"] == rec and "mbid" not in items[1]

    _transport(monkeypatch, lambda req: httpx.Response(404))
    with pytest.raises(playlists.ImportSourceError):
        asyncio.run(playlists.fetch_listenbrainz(mbid))


# --- resolve + dedupe ------------------------------------------------------------------

def _album(fid, title, artist, in_lib=False):
    return {"type": "album", "foreignId": fid, "title": title, "artist": artist, "year": 1997,
            "albumType": "Album", "imageUrl": None, "inLibrary": in_lib, "requested": False}


def _stub_resolvers(monkeypatch, owned=None):
    album_calls: list[str] = []
    mb_calls: list[str] = []

    async def _search(term, kind):
        album_calls.append(term)
        return {
            "Radiohead OK Computer": [_album("rg-okc", "OK Computer (Remastered)", "Radiohead")],
            "Daft Punk Discovery": [_album("rg-disc", "Discovery", "Daft Punk")],
        }.get(term, [_album("rg-noise", "Something Else", "Other")])

    async def _tracks(query, limit=25):
        mb_calls.append(query)
        if query.startswith("rid:"):
            return [{"albumForeignId": "rg-okc", "albumTitle": "OK Computer",
                     "artist": "Radiohead", "title": "Airbag", "year": 1997}]
        if "Wonderwall" in query:
            return [{"albumForeignId": "rg-mg", "albumTitle": "(What's the Story) Morning Glory?",
                     "artist": "Oasis", "title": "Wonderwall", "albumType": "Album"}]
        if "Fake" in query:
            return [{"albumForeignId": "rg-x", "albumTitle": "X", "artist": "Nobody Related"}]
        return []

    async def _owned():
        return owned

    monkeypatch.setattr(lidarr, "search", _search)
    monkeypatch.setattr(lidarr, "search_tracks", _tracks)
    monkeypatch.setattr(playlists, "_owned_album_ids", _owned)
    return album_calls, mb_calls


def test_resolve_dedupes_to_albums_with_counts(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    album_calls, mb_calls = _stub_resolvers(monkeypatch, owned={"rg-disc"})
    db.upsert_request(type="album", foreign_id="rg-mg", title="MG", artist="Oasis",
                      image_url=None, lidarr_artist_id=None, lidarr_album_id=None,
                      status="pending", user_id=1)
    items = [
        {"artist": "Radiohead", "track": "Airbag", "album": "OK Computer", "line": "a"},
        {"artist": "Radiohead", "track": "Paranoid Android", "album": "OK Computer", "line": "b"},
        {"artist": "Radiohead", "track": "Lucky", "mbid": "m1", "line": "c"},
        {"artist": "Daft Punk", "title": "Discovery", "line": "d"},
        {"artist": "Oasis", "title": "Wonderwall", "line": "e"},
        {"artist": "Nobody", "title": "Nothing", "line": "f"},
        {"artist": "Someone", "title": "Fake Song", "line": "g"},   # artist mismatch
    ]
    seen = []
    res = asyncio.run(playlists.resolve(items, lambda d, t: seen.append((d, t))))
    by = {a["foreignId"]: a for a in res["albums"]}
    assert res["albums"][0]["foreignId"] == "rg-okc"      # most tracks first
    assert by["rg-okc"]["tracksMatched"] == 3
    assert by["rg-okc"]["trackTitles"] == ["Airbag", "Paranoid Android", "Lucky"]
    assert by["rg-disc"]["inLibrary"] is True and by["rg-okc"]["inLibrary"] is False
    assert by["rg-mg"]["requested"] is True
    assert res["unmatched"] == ["f", "g"]
    assert seen[-1] == (7, 7)
    # Album lookups are cached per artist+album: OK Computer looked up once.
    assert album_calls.count("Radiohead OK Computer") == 1
    assert "rid:m1" in mb_calls


# --- job lifecycle -----------------------------------------------------------------------

async def _wait(job_id, uid):
    for _ in range(200):
        job = await main.import_job(job_id, user=_User(uid))
        if job["state"] != "running":
            return job
        await asyncio.sleep(0.01)
    raise AssertionError("job never finished")


def test_job_lifecycle_ownership_and_confirm(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _stub_resolvers(monkeypatch, owned={"rg-disc"})
    processed: list[str] = []

    async def _fake_process(rid, type, foreign_id):
        processed.append(foreign_id)

    monkeypatch.setattr(main, "_process_request", _fake_process)
    text = "Radiohead - OK Computer\nDaft Punk - Discovery\nOasis - Wonderwall\njunk line"

    async def scenario():
        started = await main.import_preview(ImportPreviewIn(text=text), user=_User(1))
        assert started["state"] == "running"
        jid = started["jobId"]
        # Another user can't see or confirm it.
        with pytest.raises(HTTPException) as e:
            await main.import_job(jid, user=_User(2))
        assert e.value.status_code == 404
        job = await _wait(jid, 1)
        assert job["state"] == "done"
        assert job["progress"] == {"done": 3, "total": 3}
        result = job["result"]
        assert result["source"] == "text" and result["unmatched"] == ["junk line"]
        assert {a["foreignId"] for a in result["albums"]} == {"rg-okc", "rg-disc", "rg-mg"}
        with pytest.raises(HTTPException) as e:
            await main.import_confirm(ImportConfirmIn(jobId=jid, foreignIds=["rg-okc"]),
                                      user=_User(2))
        assert e.value.status_code == 404
        out = await main.import_confirm(
            ImportConfirmIn(jobId=jid, foreignIds=["rg-okc", "rg-disc", "rg-mg", "bogus"]),
            user=_User(1))
        await asyncio.gather(*list(main._background_tasks))
        # Confirming twice is refused.
        with pytest.raises(HTTPException) as e:
            await main.import_confirm(ImportConfirmIn(jobId=jid, foreignIds=["rg-okc"]),
                                      user=_User(1))
        assert e.value.status_code == 409
        return out

    out = asyncio.run(scenario())
    assert out["queued"] == 2 and out["skipped"] == 2      # in-library + bogus skipped
    batch = db.get_batch(out["batchId"])
    assert batch["kind"] == "playlist" and batch["title"] == "Pasted list"
    assert batch["total"] == 2 and batch["user_id"] == 1
    rows = [r for r in db.list_requests(user_id=1) if r["batch_id"] == out["batchId"]]
    assert sorted(r["foreign_id"] for r in rows) == ["rg-mg", "rg-okc"]
    assert sorted(processed) == ["rg-mg", "rg-okc"]


def test_job_error_expiry_and_limits(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _stub_resolvers(monkeypatch)

    async def scenario():
        with pytest.raises(HTTPException) as e:
            await main.import_preview(ImportPreviewIn(text="  "), user=_User(1))
        assert e.value.status_code == 400
        bad = await main.import_preview(
            ImportPreviewIn(url="https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"),
            user=_User(1))
        job = await _wait(bad["jobId"], 1)
        assert job["state"] == "error" and "Spotify" in job["error"]
        # Not finished → can't confirm; too many running → 429.
        gate = asyncio.Event()

        async def _slow(items, progress=None):
            await gate.wait()
            return {"albums": [], "unmatched": []}

        monkeypatch.setattr(playlists, "resolve", _slow)
        j1 = await main.import_preview(ImportPreviewIn(text="A - B"), user=_User(1))
        await main.import_preview(ImportPreviewIn(text="A - B"), user=_User(1))
        with pytest.raises(HTTPException) as e:
            await main.import_preview(ImportPreviewIn(text="A - B"), user=_User(1))
        assert e.value.status_code == 429
        with pytest.raises(HTTPException) as e:
            await main.import_confirm(ImportConfirmIn(jobId=j1["jobId"], foreignIds=[]),
                                      user=_User(1))
        assert e.value.status_code == 409
        gate.set()
        await asyncio.sleep(0.05)
        # Expired jobs are gone.
        for j in playlists._jobs.values():
            j.created -= playlists.JOB_TTL_SECONDS + 1
        with pytest.raises(HTTPException) as e:
            await main.import_job(j1["jobId"], user=_User(1))
        assert e.value.status_code == 404

    monkeypatch.setattr(config, "SPOTIFY_CLIENT_ID", "")
    asyncio.run(scenario())


def test_confirm_nothing_eligible_makes_no_batch(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _stub_resolvers(monkeypatch, owned={"rg-disc"})

    async def scenario():
        s = await main.import_preview(ImportPreviewIn(text="Daft Punk - Discovery"), user=_User(1))
        await _wait(s["jobId"], 1)
        return await main.import_confirm(ImportConfirmIn(jobId=s["jobId"], foreignIds=["rg-disc"]),
                                         user=_User(1))

    out = asyncio.run(scenario())
    assert out == {"batchId": None, "queued": 0, "skipped": 1}
    assert db.list_batches() == []


def test_throttle_spaces_calls(monkeypatch):
    t = playlists._Throttle(0.05)

    async def run():
        loop = asyncio.get_running_loop()
        start = loop.time()
        for _ in range(3):
            await t.wait()
        return loop.time() - start

    assert asyncio.run(run()) >= 0.09


def test_jspf_payload_roundtrip():
    # identifier given as a bare string still yields the MBID.
    title, items = playlists.parse_jspf(json.loads(json.dumps({"playlist": {"track": [
        {"title": "T", "creator": "A",
         "identifier": "https://musicbrainz.org/recording/8f3471b5-7e6a-48da-86a9-c1c07a0f47ae"}
    ]}})))
    assert title == "ListenBrainz playlist" and items[0]["mbid"].startswith("8f3471b5")


def test_pasted_song_prefers_its_album_over_the_single(tmp_path, monkeypatch):
    """"Radiohead - Karma Police" also exists as a Single release group; the
    playlist line means the song, so it resolves to OK Computer. A title that
    only exists as a single (no song match) still falls back to that single."""
    _setup(tmp_path, monkeypatch)

    async def _search(term, kind):
        title = term.split(" ", 1)[1]
        return [{"type": "album", "foreignId": f"single-{title}", "title": title,
                 "artist": "Radiohead", "albumType": "Single"}]

    async def _tracks(query, limit=25):
        if "Karma Police" in query:
            return [{"albumForeignId": "rg-okc", "albumTitle": "OK Computer",
                     "artist": "Radiohead", "title": "Karma Police", "albumType": "Album"}]
        return []

    async def _owned():
        return set()

    monkeypatch.setattr(lidarr, "search", _search)
    monkeypatch.setattr(lidarr, "search_tracks", _tracks)
    monkeypatch.setattr(playlists, "_owned_album_ids", _owned)
    items = [{"artist": "Radiohead", "title": "Karma Police", "line": "a"},
             {"artist": "Radiohead", "title": "Rare B-Side", "line": "b"}]
    res = asyncio.run(playlists.resolve(items))
    ids = {a["foreignId"] for a in res["albums"]}
    assert ids == {"rg-okc", "single-Rare B-Side"}
    assert res["unmatched"] == []


def test_song_lookup_tries_studio_albums_then_falls_back(tmp_path, monkeypatch):
    """The first MusicBrainz query is limited to official studio albums; a song
    that only exists on a single/soundtrack is found by the unfiltered retry."""
    _setup(tmp_path, monkeypatch)
    queries: list[str] = []

    async def _search(term, kind):
        return []

    async def _tracks(query, limit=25):
        queries.append(query)
        if "primarytype:album" in query:
            return []
        return [{"albumForeignId": "rg-ost", "albumTitle": "Some OST",
                 "artist": "Radiohead", "title": "Exit Music", "albumType": "Album"}]

    async def _owned():
        return set()

    monkeypatch.setattr(lidarr, "search", _search)
    monkeypatch.setattr(lidarr, "search_tracks", _tracks)
    monkeypatch.setattr(playlists, "_owned_album_ids", _owned)
    res = asyncio.run(playlists.resolve([{"artist": "Radiohead", "title": "Exit Music",
                                          "line": "a"}]))
    assert [a["foreignId"] for a in res["albums"]] == ["rg-ost"]
    assert "status:official AND primarytype:album" in queries[0]
    assert "primarytype" not in queries[1]


def test_search_tracks_retries_once_on_musicbrainz_503(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    hits = []
    rec = {"id": "rec1", "title": "Song", "artist-credit": [{"name": "Band"}],
           "releases": [{"status": "Official", "date": "2001",
                         "release-group": {"id": "rg1", "title": "LP",
                                           "primary-type": "Album"}}]}

    def handler(request):
        hits.append(1)
        if len(hits) == 1:
            return httpx.Response(503, json={"error": "rate limited"})
        return httpx.Response(200, json={"recordings": [rec]})

    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient
    monkeypatch.setattr(lidarr.httpx, "AsyncClient",
                        lambda *a, **kw: real(*a, transport=transport, **kw))
    monkeypatch.setattr(lidarr.asyncio, "sleep", _no_sleep)
    out = asyncio.run(lidarr.search_tracks("recording:Song"))
    assert len(hits) == 2 and out[0]["albumForeignId"] == "rg1"


async def _no_sleep(_s):
    return None


def test_search_tracks_keeps_best_recording_of_a_song(tmp_path, monkeypatch):
    """Many recordings of one song: keep the one on the official studio album,
    not whichever (live bootleg) MusicBrainz listed first."""
    _setup(tmp_path, monkeypatch)

    def rec(rid, rg, status, secondary):
        return {"id": rid, "title": "Karma Police", "artist-credit": [{"name": "Radiohead"}],
                "releases": [{"status": status, "date": "1997",
                              "release-group": {"id": rg, "title": rg, "primary-type": "Album",
                                                "secondary-types": secondary}}]}

    recs = [rec("r-live", "bootleg-live", "Bootleg", ["Live"]),
            rec("r-comp", "now-97", "Official", ["Compilation"]),
            rec("r-studio", "ok-computer", "Official", [])]
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"recordings": recs}))
    real = httpx.AsyncClient
    monkeypatch.setattr(lidarr.httpx, "AsyncClient",
                        lambda *a, **kw: real(*a, transport=transport, **kw))
    out = asyncio.run(lidarr.search_tracks("recording:Karma Police"))
    assert len(out) == 1 and out[0]["albumForeignId"] == "ok-computer"
