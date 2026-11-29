"""'Because you have X' recommendations: ListenBrainz parsing (real response shape,
trimmed, in fixtures/), the Last.fm fallback, the 7-day similar_cache, seed
picking, aggregation/scoring/because, library + Various Artists exclusion, the
building flag, and the artist-page similar endpoint's inLibrary flag.
No network: upstream calls go through an httpx.MockTransport."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from app import config, db, main, recommend

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "listenbrainz_similar_radiohead.json").read_text()
)
RADIOHEAD = "a74b1b7f-71a5-4011-9441-d0b5e4122711"
NIRVANA = "5b11f4ce-a62d-471e-81fc-a69a8278c7da"
VA = recommend.VARIOUS_ARTISTS_MBID

LASTFM_PAYLOAD = {
    "similarartists": {
        "artist": [
            {"name": "Thom Yorke", "mbid": "8ed2e0b3-aa4c-4e13-bec3-dc7393ed4d6b",
             "match": "1", "url": "https://www.last.fm/music/Thom+Yorke"},
            {"name": "No MBID Band", "mbid": "", "match": "0.9"},
            {"name": "Atoms for Peace", "mbid": "f1a3a0b8-5f5c-4b8a-a7a8-1b3e5d3c3a11",
             "match": "0.5"},
        ],
        "@attr": {"artist": "Radiohead"},
    }
}


class _User:
    id = 1
    username = "u1"
    role = "user"
    is_admin = False


class _Req:
    """Just enough of a Starlette Request for client_ip()/the rate limiter."""
    headers: dict = {}

    class client:
        host = "10.0.0.9"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "rec.db"))
    monkeypatch.setattr(config, "APP_PASS_HASH", "")
    monkeypatch.setattr(config, "RECOMMENDATIONS_ENABLED", True)
    monkeypatch.setattr(config, "LASTFM_API_KEY", "")
    monkeypatch.setattr(recommend, "FETCH_DELAY_SECONDS", 0)
    monkeypatch.setattr(recommend, "_http", None)
    monkeypatch.setattr(recommend, "_items", [])
    monkeypatch.setattr(recommend, "_built_at", None)
    monkeypatch.setattr(recommend, "_last_attempt", None)
    monkeypatch.setattr(recommend, "_build_task", None)
    monkeypatch.setattr(recommend, "_library_cache", (0.0, []))
    db.init()


def _mock_upstream(monkeypatch, handler):
    calls: list[httpx.Request] = []

    def _h(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    monkeypatch.setattr(recommend, "_transport", httpx.MockTransport(_h))
    monkeypatch.setattr(recommend, "_http", None)
    return calls


def _library(monkeypatch, rows):
    async def _lib():
        return rows

    monkeypatch.setattr(recommend, "_library_artists", _lib)
    monkeypatch.setattr(recommend, "_library_cached", _lib)


def _artist(mbid, name, tracks=10, added="2025-01-01T00:00:00Z"):
    return {"foreignArtistId": mbid, "artistName": name, "added": added,
            "statistics": {"trackFileCount": tracks}}


# --- parsing ---------------------------------------------------------------

def test_parse_listenbrainz_real_shape_normalises_and_drops_va():
    items = recommend.parse_listenbrainz(FIXTURE)
    assert items[0] == {"mbid": NIRVANA, "name": "Nirvana", "score": 1.0}
    assert all(0 < i["score"] <= 1 for i in items)
    assert VA not in {i["mbid"] for i in items}
    assert len(items) == len([r for r in FIXTURE if r["artist_mbid"] != VA])


def test_parse_listenbrainz_legacy_dataset_wrapper():
    wrapped = [{"type": "dataset", "data": FIXTURE[:2]}]
    items = recommend.parse_listenbrainz(wrapped)
    assert [i["name"] for i in items] == ["Nirvana", "Red Hot Chili Peppers"]


def test_parse_listenbrainz_garbage_is_empty():
    assert recommend.parse_listenbrainz({"error": "nope"}) == []
    assert recommend.parse_listenbrainz([]) == []


def test_parse_lastfm_skips_rows_without_mbid():
    items = recommend.parse_lastfm(LASTFM_PAYLOAD)
    assert [i["name"] for i in items] == ["Thom Yorke", "Atoms for Peace"]
    assert items[1]["score"] == 0.5


# --- fetch + fallback + cache ---------------------------------------------

def test_listenbrainz_request_uses_configured_algorithm_and_user_agent(monkeypatch):
    monkeypatch.setattr(config, "LISTENBRAINZ_SIMILAR_ALGORITHM", "algo_x")
    calls = _mock_upstream(monkeypatch, lambda r: httpx.Response(200, json=FIXTURE))
    items, fetched = asyncio.run(recommend.similar_artists(RADIOHEAD))
    assert fetched and items[0]["name"] == "Nirvana"
    assert calls[0].url.host == "labs.api.listenbrainz.org"
    assert calls[0].url.params["algorithm"] == "algo_x"
    assert calls[0].url.params["artist_mbids"] == RADIOHEAD
    assert calls[0].headers["user-agent"] == config.MUSICBRAINZ_USER_AGENT


def test_lastfm_fallback_when_listenbrainz_errors(monkeypatch):
    monkeypatch.setattr(config, "LASTFM_API_KEY", "k")

    def handler(r):
        if r.url.host == "labs.api.listenbrainz.org":
            return httpx.Response(503)
        assert r.url.params["mbid"] == RADIOHEAD
        assert r.url.params["method"] == "artist.getsimilar"
        return httpx.Response(200, json=LASTFM_PAYLOAD)

    _mock_upstream(monkeypatch, handler)
    items, _ = asyncio.run(recommend.similar_artists(RADIOHEAD))
    assert [i["name"] for i in items] == ["Thom Yorke", "Atoms for Peace"]


def test_lastfm_fallback_when_listenbrainz_empty(monkeypatch):
    monkeypatch.setattr(config, "LASTFM_API_KEY", "k")

    def handler(r):
        if r.url.host == "labs.api.listenbrainz.org":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=LASTFM_PAYLOAD)

    _mock_upstream(monkeypatch, handler)
    items, _ = asyncio.run(recommend.similar_artists(RADIOHEAD))
    assert items and items[0]["name"] == "Thom Yorke"


def test_no_lastfm_key_means_no_lastfm_call(monkeypatch):
    calls = _mock_upstream(monkeypatch, lambda r: httpx.Response(500))
    items, _ = asyncio.run(recommend.similar_artists(RADIOHEAD))
    assert items == []
    assert {c.url.host for c in calls} == {"labs.api.listenbrainz.org"}
    # Total failure isn't cached — the next build tries again.
    assert db.get_similar_cache(RADIOHEAD) is None


def test_cache_hit_within_ttl_makes_no_call(monkeypatch):
    calls = _mock_upstream(monkeypatch, lambda r: httpx.Response(200, json=FIXTURE))
    asyncio.run(recommend.similar_artists(RADIOHEAD))
    items, fetched = asyncio.run(recommend.similar_artists(RADIOHEAD))
    assert len(calls) == 1 and not fetched and items[0]["name"] == "Nirvana"


def test_cache_expires_after_seven_days(monkeypatch):
    old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    db.put_similar_cache(RADIOHEAD, [{"mbid": "x", "name": "Stale", "score": 1.0}], old)
    calls = _mock_upstream(monkeypatch, lambda r: httpx.Response(200, json=FIXTURE))
    items, fetched = asyncio.run(recommend.similar_artists(RADIOHEAD))
    assert fetched and len(calls) == 1 and items[0]["name"] == "Nirvana"
    assert db.get_similar_cache(RADIOHEAD)[0][0]["name"] == "Nirvana"


def test_stale_cache_served_when_upstream_down(monkeypatch):
    old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    db.put_similar_cache(RADIOHEAD, [{"mbid": "x", "name": "Stale", "score": 1.0}], old)
    _mock_upstream(monkeypatch, lambda r: httpx.Response(502))
    items, _ = asyncio.run(recommend.similar_artists(RADIOHEAD))
    assert items[0]["name"] == "Stale"


# --- seeds + aggregation ---------------------------------------------------

def test_pick_seeds_mixes_most_owned_and_recent_and_skips_va_and_empty():
    lib = [_artist(f"m{i}", f"A{i}", tracks=100 - i, added=f"2020-01-{i + 1:02d}") for i in range(10)]
    lib += [_artist("new", "Newest", tracks=1, added="2026-11-01"),
            _artist(VA, "Various Artists", tracks=999),
            _artist("none", "Nothing owned", tracks=0, added="2026-11-20")]
    seeds = [s["artistName"] for s in recommend.pick_seeds(lib, n=4)]
    assert seeds[:2] == ["A0", "A1"]            # most-owned half
    assert seeds[2] == "Newest"                 # then most recently added
    assert "Various Artists" not in seeds and "Nothing owned" not in seeds
    assert len(seeds) == 4


def test_aggregate_scores_breadth_and_lists_because():
    seed_results = [
        ("Radiohead", [{"mbid": "p", "name": "Portishead", "score": 0.6},
                       {"mbid": "m", "name": "Muse", "score": 1.0},
                       {"mbid": "lib", "name": "Owned", "score": 1.0},
                       {"mbid": VA, "name": "Various Artists", "score": 1.0}]),
        ("Massive Attack", [{"mbid": "p", "name": "Portishead", "score": 0.9}]),
        ("Tricky", [{"mbid": "p", "name": "Portishead", "score": 0.5}]),
        ("Björk", [{"mbid": "p", "name": "Portishead", "score": 0.4}]),
    ]
    out = recommend.aggregate(seed_results, library_mbids={"lib"})
    names = [o["artist"]["title"] for o in out]
    assert names == ["Portishead", "Muse"]   # 4 seeds × 2.4 beats 1 seed × 1.0
    p = out[0]
    assert p["because"] == ["Massive Attack", "Radiohead", "Tricky"]   # top 3 by link
    assert p["score"] == pytest.approx(2.4 * 4)
    assert p["artist"]["type"] == "artist" and p["artist"]["foreignId"] == "p"
    assert p["artist"]["imageUrl"] is None and p["artist"]["inLibrary"] is False


def test_build_excludes_library_and_va_end_to_end(monkeypatch):
    _library(monkeypatch, [_artist(RADIOHEAD, "Radiohead"), _artist(NIRVANA, "Nirvana")])
    calls = _mock_upstream(monkeypatch, lambda r: httpx.Response(
        200, json=FIXTURE if r.url.params["artist_mbids"] == RADIOHEAD else []))
    items = asyncio.run(recommend.build())
    assert len(calls) == 2   # one lookup per seed
    mbids = {i["artist"]["foreignId"] for i in items}
    assert NIRVANA not in mbids and VA not in mbids and RADIOHEAD not in mbids
    assert items and all(i["because"] == ["Radiohead"] for i in items)
    assert recommend.recommendations()["updatedAt"]


def test_build_survives_lidarr_down(monkeypatch):
    async def _down():
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(recommend, "_library_artists", _down)
    assert asyncio.run(recommend.build()) == []
    assert recommend._built_at is None


# --- endpoints -------------------------------------------------------------

def test_endpoint_reports_building_while_first_build_runs(monkeypatch):
    gate = asyncio.Event

    async def scenario():
        release = gate()

        async def slow_build():
            await release.wait()
            recommend._items = [{"artist": recommend.artist_result("z", "Zed"),
                                 "because": ["Radiohead"], "score": 1.0}]
            recommend._built_at = "2026-11-29T00:00:00+00:00"

        monkeypatch.setattr(recommend, "_safe_build", slow_build)
        first = await main.recommendations(_user=_User())
        await asyncio.sleep(0)
        during = await main.recommendations(_user=_User())
        release.set()
        await recommend._build_task
        after = await main.recommendations(_user=_User())
        return first, during, after

    first, during, after = asyncio.run(scenario())
    assert first["building"] is True and first["items"] == []
    assert during["building"] is True
    assert after["building"] is False and after["items"][0]["because"] == ["Radiohead"]


def test_endpoint_disabled(monkeypatch):
    monkeypatch.setattr(config, "RECOMMENDATIONS_ENABLED", False)
    out = asyncio.run(main.recommendations(_user=_User()))
    assert out == {"enabled": False, "building": False, "items": [], "updatedAt": None}


def test_similar_endpoint_flags_in_library(monkeypatch):
    _library(monkeypatch, [_artist(NIRVANA, "Nirvana")])
    _mock_upstream(monkeypatch, lambda r: httpx.Response(200, json=FIXTURE))
    out = asyncio.run(main.similar_artists(_Req(), RADIOHEAD, _user=_User()))
    by_name = {o["title"]: o for o in out}
    assert by_name["Nirvana"]["inLibrary"] is True
    assert by_name["Muse"]["inLibrary"] is False
    assert all(o["type"] == "artist" for o in out)
    assert VA not in {o["foreignId"] for o in out}


def test_first_retry_not_blocked_on_freshly_booted_host(monkeypatch):
    """monotonic() is small right after boot; a never-attempted build must
    still start (regression: a 0.0 sentinel blocked it for 5 minutes)."""
    monkeypatch.setattr(recommend.time, "monotonic", lambda: 10.0)
    started = []
    monkeypatch.setattr(recommend, "start_build", lambda: started.append(1))
    recommend.recommendations()
    assert started == [1]
