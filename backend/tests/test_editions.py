"""Item 2 — pick the edition before downloading: grouping releases into
editions, the recommendation, human labels, the set_album_release payload,
auto-applying the recommended edition to bulk rows, the single-edition no-op,
the reconcile re-assert and POST /api/requests/{id}/edition."""
import asyncio
import contextlib

import pytest
from fastapi import BackgroundTasks, HTTPException

from app import config, db, lidarr, main
from app.schemas import EditionIn, RequestIn


def _rel(rid, tracks, fmt="CD", date="1965-12-03T00:00:00Z", country=("United Kingdom",),
         status="Official", media=1, title="Rubber Soul", dis=""):
    return {
        "foreignReleaseId": rid, "trackCount": tracks, "format": fmt, "releaseDate": date,
        "country": list(country), "status": status, "mediumCount": media, "title": title,
        "disambiguation": dis, "monitored": False, "id": 0,
    }


# Shaped like Lidarr's album/lookup releases[] for Rubber Soul (trimmed).
RELEASES = [
    _rel("uk-lp", 14, fmt='12" Vinyl', date="1965-12-03T00:00:00Z"),
    _rel("us-lp", 12, fmt='12" Vinyl', date="1965-12-06T00:00:00Z", country=("United States",)),
    _rel("cd-87", 14, fmt="CD", date="1987-04-30T00:00:00Z"),
    _rel("cd-09", 14, fmt="CD", date="2009-09-09T00:00:00Z", dis="2009 remaster"),
    _rel("dig", 14, fmt="Digital Media", date=None, country=()),
    _rel("mono-box", 28, fmt="2xCD", date="2009-09-09T00:00:00Z", media=2,
         title="Rubber Soul (Mono + Stereo)"),
    _rel("boot", 30, fmt="CD", status="Bootleg", date="1970-01-01T00:00:00Z"),
]


def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "ed.db"))
    monkeypatch.setattr(config, "APP_PASS_HASH", "")
    monkeypatch.setattr(config, "SOULARR_ENABLED", False)
    lidarr._editions_cache.clear()
    db.init()


class _User:
    def __init__(self, uid):
        self.id, self.username, self.role, self.is_admin = uid, f"u{uid}", "user", False


# --- grouping + recommendation + labels ------------------------------------

def test_groups_by_track_and_disc_count_official_only():
    editions, index = lidarr.group_editions(RELEASES)
    keys = [e["key"] for e in editions]
    assert keys[0] == "14x1"                     # recommended first
    assert set(keys) == {"14x1", "12x1", "28x2"}  # bootleg 30-track dropped
    assert "boot" not in index
    std = editions[0]
    assert std["recommended"] and sum(e["recommended"] for e in editions) == 1
    assert std["releaseCount"] == 4
    assert std["representativeReleaseId"] == "dig"   # Digital beats the earlier vinyl/CDs
    assert std["year"] == 1965
    assert std["formats"][0] == "CD" and set(std["formats"]) == {"CD", "Vinyl", "Digital"}
    assert std["countries"] == ["United Kingdom"]
    assert index["cd-09"] == "14x1" and index["mono-box"] == "28x2"


def test_representative_prefers_digital_then_cd_then_earliest():
    vinyl, cd_late, cd_early = (
        _rel("v", 10, fmt='12" Vinyl', date="1971-01-01T00:00:00Z"),
        _rel("cd2", 10, fmt="CD", date="1999-01-01T00:00:00Z"),
        _rel("cd1", 10, fmt="CD", date="1987-01-01T00:00:00Z"),
    )
    (e,), _ = lidarr.group_editions([vinyl, cd_late, cd_early])
    assert e["representativeReleaseId"] == "cd1"   # CD over vinyl, earliest CD
    assert e["year"] == 1971                         # year stays the group's earliest
    (e,), _ = lidarr.group_editions(
        [vinyl, cd_early, _rel("d", 10, fmt="Digital Media", date="2010-01-01T00:00:00Z")])
    assert e["representativeReleaseId"] == "d"
    (e,), _ = lidarr.group_editions([_rel("cass", 10, fmt="Cassette", date="1980-01-01T00:00:00Z"),
                                     vinyl])
    assert e["representativeReleaseId"] == "v"    # neither digital nor CD → earliest


def test_labels_are_readable():
    editions, _ = lidarr.group_editions(RELEASES)
    by = {e["key"]: e for e in editions}
    assert by["14x1"]["label"] == "14 tracks · CD, Vinyl, Digital · 1965 · Remaster"
    assert by["28x2"]["label"] == "28 tracks · 2 discs · CD · 2009 · Mono"
    assert by["12x1"]["label"] == "12 tracks · Vinyl · 1965"
    assert by["12x1"]["shortLabel"] == "12-track edition"
    assert by["28x2"]["shortLabel"] == "28-track edition (Mono)"


def test_formats_and_countries_are_capped():
    rels = [_rel(f"r{i}", 10, fmt=f, country=(c,))
            for i, (f, c) in enumerate(zip(["CD", "Cassette", "DVD", "SACD", "Blu-ray", "MiniDisc"],
                                           ["UK", "US", "DE", "FR", "JP", "IT"], strict=True))]
    (e,), _ = lidarr.group_editions(rels)
    assert len(e["formats"]) == lidarr._MAX_FORMATS
    assert len(e["countries"]) == lidarr._MAX_COUNTRIES


def test_recommendation_prefers_most_common_track_count():
    # The earliest release is a 10-track promo pressing, but most releases have 12.
    rels = [_rel("early", 10, date="1990-01-01T00:00:00Z")] + [
        _rel(f"std{i}", 12, date=f"199{i}-05-01T00:00:00Z") for i in range(1, 4)
    ]
    editions, _ = lidarr.group_editions(rels)
    rec = next(e for e in editions if e["recommended"])
    assert rec["trackCount"] == 12 and rec["representativeReleaseId"] == "std1"


def test_unofficial_only_album_still_has_editions():
    (e,), _ = lidarr.group_editions([_rel("b", 9, status="Bootleg")])
    assert e["recommended"] and e["trackCount"] == 9


def test_norm_format():
    assert lidarr._norm_format('12" Vinyl') == ["Vinyl"]
    assert lidarr._norm_format("2xCD") == ["CD"]
    assert lidarr._norm_format("CD, DVD") == ["CD", "DVD"]
    assert lidarr._norm_format("Digital Media") == ["Digital"]
    assert lidarr._norm_format(None) == []


# --- set_album_release ------------------------------------------------------

class _Resp:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def _fake_lidarr(monkeypatch, album: dict):
    calls: list = []

    class _C:
        async def get(self, path, params=None):
            calls.append(("GET", path))
            return _Resp(album)

        async def put(self, path, json=None):
            calls.append(("PUT", path, json))
            album.update(json)
            return _Resp(json)

    @contextlib.asynccontextmanager
    async def _client():
        yield _C()

    monkeypatch.setattr(lidarr, "_client", _client)
    return calls


def _library_album():
    return {
        "id": 7, "title": "Rubber Soul", "anyReleaseOk": True, "monitored": True,
        "releases": [
            {"id": 1, "foreignReleaseId": "mono-box", "monitored": True, "trackCount": 28},
            {"id": 2, "foreignReleaseId": "uk-lp", "monitored": False, "trackCount": 14},
            {"id": 3, "foreignReleaseId": "cd-87", "monitored": False, "trackCount": 14},
        ],
    }


def test_set_album_release_puts_one_monitored_release(monkeypatch):
    calls = _fake_lidarr(monkeypatch, _library_album())
    assert asyncio.run(lidarr.set_album_release(7, "uk-lp")) is True
    put = [c for c in calls if c[0] == "PUT"]
    assert len(put) == 1 and put[0][1] == "/album/7"
    payload = put[0][2]
    assert payload["anyReleaseOk"] is False
    assert [r["foreignReleaseId"] for r in payload["releases"] if r["monitored"]] == ["uk-lp"]
    assert payload["title"] == "Rubber Soul"   # full object, not a partial patch


def test_set_album_release_loose_keeps_any_release_ok(monkeypatch):
    calls = _fake_lidarr(monkeypatch, _library_album())
    assert asyncio.run(lidarr.set_album_release(7, "uk-lp", strict=False)) is True
    payload = [c for c in calls if c[0] == "PUT"][0][2]
    assert payload["anyReleaseOk"] is True
    assert [r["foreignReleaseId"] for r in payload["releases"] if r["monitored"]] == ["uk-lp"]
    # An explicit choice later tightens it.
    calls.clear()
    asyncio.run(lidarr.set_album_release(7, "uk-lp", strict=True))
    assert [c for c in calls if c[0] == "PUT"][0][2]["anyReleaseOk"] is False


def test_set_album_release_noop_when_already_applied(monkeypatch):
    calls = _fake_lidarr(monkeypatch, _library_album())
    asyncio.run(lidarr.set_album_release(7, "uk-lp"))
    calls.clear()
    assert asyncio.run(lidarr.set_album_release(7, "uk-lp")) is True
    assert not [c for c in calls if c[0] == "PUT"]


def test_set_album_release_unknown_release(monkeypatch):
    calls = _fake_lidarr(monkeypatch, _library_album())
    assert asyncio.run(lidarr.set_album_release(7, "nope")) is False
    assert not [c for c in calls if c[0] == "PUT"]


def test_ensure_album_monitored_reasserts_release(monkeypatch):
    album = _library_album()   # Lidarr flipped back to the 28-track box set
    album["statistics"] = {"trackCount": 28, "trackFileCount": 0}
    applied = []

    async def _get_album(aid):
        return album

    async def _set_release(aid, rel, strict=True):
        applied.append((aid, rel, strict))
        return True

    class _A:
        async def get(self, path, params=None):
            return _Resp({"monitored": True})

    @contextlib.asynccontextmanager
    async def _client():
        yield _A()

    monkeypatch.setattr(lidarr, "_get_album", _get_album)
    monkeypatch.setattr(lidarr, "set_album_release", _set_release)
    monkeypatch.setattr(lidarr, "_client", _client)
    assert asyncio.run(lidarr.ensure_album_monitored(5, 7, release_foreign_id="uk-lp"))
    assert applied == [(7, "uk-lp", True)]
    # An auto-applied (not explicit) edition is re-pinned loosely.
    applied.clear()
    asyncio.run(lidarr.ensure_album_monitored(5, 7, release_foreign_id="uk-lp",
                                              release_explicit=False))
    assert applied == [(7, "uk-lp", False)]
    # Without a chosen edition the release is left alone.
    applied.clear()
    asyncio.run(lidarr.ensure_album_monitored(5, 7))
    assert applied == []


def test_loose_edition_not_repinned_once_files_are_linked(monkeypatch):
    # Lidarr imported the files as a sibling release (allowed by
    # anyReleaseOk=true) and switched the monitored release to it. Pinning
    # ours back would unlink the files and the album would be grabbed again.
    album = _library_album()
    album["statistics"] = {"trackCount": 14, "trackFileCount": 14}
    applied = []

    async def _get_album(aid):
        return album

    async def _set_release(aid, rel, strict=True):
        applied.append((aid, rel, strict))
        return True

    monkeypatch.setattr(lidarr, "_get_album", _get_album)
    monkeypatch.setattr(lidarr, "set_album_release", _set_release)
    assert asyncio.run(lidarr.ensure_album_monitored(5, 7, release_foreign_id="cd-87",
                                                     release_explicit=False))
    assert applied == []
    # A user-picked edition is still enforced.
    asyncio.run(lidarr.ensure_album_monitored(5, 7, release_foreign_id="cd-87"))
    assert applied == [(7, "cd-87", True)]


# --- request_album applies the edition --------------------------------------

def _stub_request_album(monkeypatch, releases):
    applied: list = []

    async def _lookup(fid):
        return {"foreignAlbumId": fid, "title": "Rubber Soul", "images": [],
                "artist": {"artistName": "The Beatles", "foreignArtistId": "art"},
                "releases": releases}

    async def _find(fid):
        return {"id": 10}

    async def _noop(*a, **k):
        return None

    async def _wait(artist_id, fid, **kw):
        return {"id": 7}

    async def _monitor(artist_id, album_id):
        return True

    async def _set_release(album_id, rel, strict=True):
        applied.append((album_id, rel, strict))
        return True

    async def _get_album(album_id):
        return {"id": album_id, "statistics": {"trackCount": 0, "trackFileCount": 0}}

    monkeypatch.setattr(lidarr, "_get_album", _get_album)
    monkeypatch.setattr(lidarr, "lookup_album_by_id", _lookup)
    monkeypatch.setattr(lidarr, "find_library_artist", _find)
    monkeypatch.setattr(lidarr, "set_artist_monitored", _noop)
    monkeypatch.setattr(lidarr, "_wait_for_album", _wait)
    monkeypatch.setattr(lidarr, "_monitor_album", _monitor)
    monkeypatch.setattr(lidarr, "album_search", _noop)
    monkeypatch.setattr(lidarr, "set_album_release", _set_release)
    lidarr._editions_cache.clear()
    return applied


def test_request_album_applies_chosen_edition(monkeypatch):
    applied = _stub_request_album(monkeypatch, RELEASES)
    res = asyncio.run(lidarr.request_album("rg", release_foreign_id="mono-box"))
    assert applied == [(7, "mono-box", True)]   # explicit → strict
    assert res["release_foreign_id"] == "mono-box"
    assert res["release_label"] == "28-track edition (Mono)"


def test_request_album_without_choice_applies_recommended(monkeypatch):
    applied = _stub_request_album(monkeypatch, RELEASES)
    res = asyncio.run(lidarr.request_album("rg"))
    assert applied == [(7, "dig", False)]   # auto-recommended → anyReleaseOk stays true
    assert res["release_label"].startswith("14-track edition")


def test_request_album_single_edition_leaves_lidarr_defaults(monkeypatch):
    applied = _stub_request_album(monkeypatch, [_rel("a", 10), _rel("b", 10, fmt="Digital Media")])
    res = asyncio.run(lidarr.request_album("rg"))
    assert applied == []
    assert res["release_foreign_id"] is None and res["release_label"] is None


def test_bulk_rows_get_recommended_edition_stored(tmp_path, monkeypatch):
    """A bulk row (no releaseForeignId) is processed with the recommended
    edition, and the row records what was applied."""
    _setup(tmp_path, monkeypatch)
    applied = _stub_request_album(monkeypatch, RELEASES)

    async def _status(album_id, artist_id):
        return "pending"

    monkeypatch.setattr(lidarr, "request_status", _status)
    row = db.upsert_request(type="album", foreign_id="rg", title="Rubber Soul", artist="The Beatles",
                            image_url=None, lidarr_artist_id=None, lidarr_album_id=None,
                            status="pending", user_id=1)
    asyncio.run(main._process_request(row["id"], "album", "rg"))
    stored = db.get_request(row["id"])
    assert applied == [(7, "dig", False)]
    assert stored["release_foreign_id"] == "dig"
    assert stored["release_explicit"] == 0
    assert stored["release_label"].startswith("14-track edition")
    assert main._to_out(stored)["editionLabel"] == stored["release_label"]


def test_process_request_non_explicit_row_edition_is_loose(tmp_path, monkeypatch):
    """A release on the row that the user didn't pick (a bulk release_ids map,
    or a retried auto-applied row) is monitored but pinned loosely."""
    _setup(tmp_path, monkeypatch)
    applied = _stub_request_album(monkeypatch, RELEASES)

    async def _status(album_id, artist_id):
        return "pending"

    monkeypatch.setattr(lidarr, "request_status", _status)
    row = db.upsert_request(type="album", foreign_id="rg", title="Rubber Soul", artist=None,
                            image_url=None, lidarr_artist_id=None, lidarr_album_id=None,
                            status="pending", user_id=1, release_foreign_id="us-lp")
    asyncio.run(main._process_request(row["id"], "album", "rg"))
    assert applied == [(7, "us-lp", False)]
    stored = db.get_request(row["id"])
    assert stored["release_label"] == "12-track edition" and stored["release_explicit"] == 0


def test_create_request_with_chosen_edition_is_strict(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    applied = _stub_request_album(monkeypatch, RELEASES)

    async def _status(album_id, artist_id):
        return "pending"

    monkeypatch.setattr(lidarr, "request_status", _status)
    bg = BackgroundTasks()
    out = asyncio.run(main.create_request(
        RequestIn(type="album", foreignId="rg", releaseForeignId="mono-box"), bg, _User(1)))
    assert db.get_request(out["id"])["release_explicit"] == 1
    asyncio.run(main._process_request(out["id"], "album", "rg"))   # what the bg task runs
    assert applied == [(7, "mono-box", True)]
    stored = db.get_request(out["id"])
    assert stored["release_explicit"] == 1 and stored["release_foreign_id"] == "mono-box"


# --- POST /api/requests/{id}/edition ----------------------------------------

def _edition_env(tmp_path, monkeypatch, *, status="failed", album_id=7):
    _setup(tmp_path, monkeypatch)
    calls: list = []

    async def _lookup(fid):
        return {"releases": RELEASES}

    async def _set_release(aid, rel, strict=True):
        calls.append(("release", aid, rel, strict))
        return True

    async def _monitor(ids, monitored=True):
        calls.append(("monitor", list(ids)))

    async def _artist_on(aid, monitored=True):
        calls.append(("artist", aid))

    async def _search(ids):
        calls.append(("search", list(ids)))

    monkeypatch.setattr(lidarr, "lookup_album_by_id", _lookup)
    monkeypatch.setattr(lidarr, "set_album_release", _set_release)
    monkeypatch.setattr(lidarr, "set_album_monitored", _monitor)
    monkeypatch.setattr(lidarr, "set_artist_monitored", _artist_on)
    monkeypatch.setattr(lidarr, "album_search", _search)
    row = db.upsert_request(type="album", foreign_id="rg", title="Rubber Soul", artist=None,
                            image_url=None, lidarr_artist_id=10, lidarr_album_id=album_id,
                            status=status, user_id=1)
    return row, calls


def _change(rid, rel, user):
    return asyncio.run(main.change_edition(rid, EditionIn(releaseForeignId=rel),
                                           BackgroundTasks(), user))


def test_change_edition_switches_and_searches(tmp_path, monkeypatch):
    row, calls = _edition_env(tmp_path, monkeypatch)
    db.bump_search_attempt(row["id"], 3)
    res = _change(row["id"], "cd-87", _User(1))
    assert res["ok"] and "14-track edition" in res["message"]
    assert calls[0] == ("release", 7, "cd-87", True)   # user choice → strict
    assert ("search", [7]) in calls
    stored = db.get_request(row["id"])
    assert stored["release_foreign_id"] == "cd-87" and stored["release_explicit"] == 1
    assert stored["status"] == "pending" and stored["search_attempts"] == 0


def test_change_edition_auth(tmp_path, monkeypatch):
    row, calls = _edition_env(tmp_path, monkeypatch)
    with pytest.raises(HTTPException) as e:
        _change(row["id"], "cd-87", _User(2))
    assert e.value.status_code == 403
    assert calls == []
    with pytest.raises(HTTPException) as e:
        _change(9999, "cd-87", _User(1))
    assert e.value.status_code == 404


def test_change_edition_409_when_available(tmp_path, monkeypatch):
    row, calls = _edition_env(tmp_path, monkeypatch, status="available")
    with pytest.raises(HTTPException) as e:
        _change(row["id"], "cd-87", _User(1))
    assert e.value.status_code == 409
    assert calls == []


def test_change_edition_rejects_foreign_release(tmp_path, monkeypatch):
    row, _ = _edition_env(tmp_path, monkeypatch)
    with pytest.raises(HTTPException) as e:
        _change(row["id"], "boot", _User(1))   # bootleg: not an offered edition
    assert e.value.status_code == 400


def test_change_edition_before_album_is_in_lidarr(tmp_path, monkeypatch):
    row, calls = _edition_env(tmp_path, monkeypatch, status="pending", album_id=None)
    res = _change(row["id"], "mono-box", _User(1))
    assert res["ok"] and calls == []
    assert db.get_request(row["id"])["release_foreign_id"] == "mono-box"


def test_editions_endpoint(monkeypatch):
    lidarr._editions_cache.clear()

    async def _lookup(fid):
        return {"releases": RELEASES}

    monkeypatch.setattr(lidarr, "lookup_album_by_id", _lookup)

    class _Req:
        headers: dict = {}
        client = type("C", (), {"host": "1.2.3.4"})()

    out = asyncio.run(main.album_editions(_Req(), "rg", _User(1)))
    assert out[0]["recommended"] and out[0]["label"].startswith("14 tracks")


def test_auto_edition_not_applied_to_an_album_with_files(monkeypatch):
    # Requesting an album that already has files must not re-pin the
    # recommended edition over the release those files are linked to.
    album = _library_album()
    applied = []

    async def _editions(*_a):
        return [{"recommended": True, "representativeReleaseId": "uk-lp", "shortLabel": "LP"},
                {"recommended": False, "representativeReleaseId": "cd-87", "shortLabel": "CD"}], {}

    async def _edition(*_a):
        return {"shortLabel": "LP"}

    async def _get_album(aid):
        return album

    async def _set_release(aid, rel, strict=True):
        applied.append((rel, strict))
        return True

    monkeypatch.setattr(lidarr, "_editions_with_index", _editions)
    monkeypatch.setattr(lidarr, "edition_for_release", _edition)
    monkeypatch.setattr(lidarr, "_get_album", _get_album)
    monkeypatch.setattr(lidarr, "set_album_release", _set_release)

    album["statistics"] = {"trackCount": 14, "trackFileCount": 14}
    assert asyncio.run(lidarr._apply_edition("rg", 7, {}, None)) == (None, None)
    assert asyncio.run(lidarr._apply_edition("rg", 7, {}, "uk-lp", strict=False)) == (None, None)
    assert applied == []
    # The user's own pick is still applied, and so is the recommendation on an empty album.
    assert asyncio.run(lidarr._apply_edition("rg", 7, {}, "uk-lp")) == ("uk-lp", "LP")
    album["statistics"] = {"trackCount": 14, "trackFileCount": 0}
    assert asyncio.run(lidarr._apply_edition("rg", 7, {}, None)) == ("uk-lp", "LP")
    assert applied == [("uk-lp", True), ("uk-lp", False)]
