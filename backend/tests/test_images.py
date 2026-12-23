"""Thumbnail proxy: server-issued keys, host allowlist (incl. redirect hops), resize +
disk cache, the imageUrl serializer, and artist photos for non-library artists.
Every upstream is stubbed with httpx.MockTransport — nothing real is called."""
import asyncio
import io
import os

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import config, db, images, lidarr, main, recommend
from app.schemas import RequestOut, SearchResult

SRC = "https://images.lidarr.audio/cache/https://coverartarchive.org/release/x/1-1200.jpg"
MBID = "ada7a83c-e3e1-40f1-93f9-3e73dbc9298a"
_REAL_CLIENT = httpx.AsyncClient


def _jpeg(w=1200, h=1200) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (w, h), (200, 30, 30)).save(out, "JPEG")
    return out.getvalue()


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "img.db"))
    monkeypatch.setattr(config, "APP_PASS_HASH", "")
    monkeypatch.setattr(images, "_known", {})
    monkeypatch.setattr(config, "IMAGE_PROXY", True)
    monkeypatch.setattr(config, "TRUST_PROXY", False)
    monkeypatch.setattr(images, "_http", None)
    monkeypatch.setattr(images, "_failed", {})
    images.request_base.set("")
    db.init()


def _serve(monkeypatch, handler):
    calls = []

    def wrapped(request):
        calls.append(str(request.url))
        return handler(request)

    transport = httpx.MockTransport(wrapped)
    monkeypatch.setattr(images, "_http", httpx.AsyncClient(transport=transport))
    return calls


def _key(url):
    return url.rsplit("/", 2)[-2]


def test_proxied_url_registers_a_key_that_resolves_after_restart(monkeypatch):
    url = images.proxied(SRC)
    assert url == f"/api/img/{images.key_for(SRC)}/{images.THUMB_SIZE}"
    monkeypatch.setattr(images, "_known", {})          # simulate a restart
    assert images.source_for(_key(url)) == SRC         # persisted in SQLite


def test_unknown_or_malformed_keys_resolve_to_nothing():
    assert images.source_for("0" * 32) is None
    assert images.source_for("../../etc/passwd") is None
    assert images.source_for("ABC") is None
    assert not images.size_ok(999)


def test_disallowed_hosts_and_disabled_proxy_left_alone(monkeypatch):
    assert images.proxied("https://evil.example.com/a.jpg") == "https://evil.example.com/a.jpg"
    assert images.proxied(None) is None
    assert images.host_allowed("https://ia800.us.archive.org/x.jpg")
    assert not images.host_allowed("https://archive.org.evil.com/x.jpg")
    assert not images.host_allowed("file:///etc/passwd")
    monkeypatch.setattr(config, "IMAGE_PROXY", False)
    assert images.proxied(SRC) == SRC


def test_thumbnail_is_resized_cached_and_served_once(monkeypatch):
    calls = _serve(monkeypatch, lambda r: httpx.Response(200, content=_jpeg()))
    path = asyncio.run(images.get_thumbnail(SRC, images.THUMB_SIZE))
    with Image.open(path) as im:
        assert im.format == "WEBP" and max(im.size) == images.THUMB_SIZE
    assert os.path.getsize(path) < 40_000
    again = asyncio.run(images.get_thumbnail(SRC, images.THUMB_SIZE))
    assert again == path and len(calls) == 1


def test_redirects_followed_but_rechecked(monkeypatch):
    def handler(r):
        if r.url.host == "coverartarchive.org":
            return httpx.Response(307, headers={"location": "https://ia1.us.archive.org/c.jpg"})
        if r.url.host == "ia1.us.archive.org":
            return httpx.Response(200, content=_jpeg(500, 500))
        return httpx.Response(404)

    _serve(monkeypatch, handler)
    caa = "https://coverartarchive.org/release-group/abc/front-500"
    assert asyncio.run(images.get_thumbnail(caa, images.THUMB_SIZE))

    def evil(r):
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})

    _serve(monkeypatch, evil)
    other = "https://coverartarchive.org/release-group/def/front-500"
    assert asyncio.run(images.get_thumbnail(other, images.THUMB_SIZE)) is None


def test_cover_art_archive_goes_through_lidarr_cache_first(monkeypatch):
    caa = "https://coverartarchive.org/release-group/abc/front-250"
    calls = _serve(monkeypatch, lambda r: httpx.Response(200, content=_jpeg(250, 250)))
    assert asyncio.run(images.get_thumbnail(caa, images.THUMB_SIZE))
    assert calls == ["https://images.lidarr.audio/cache/" + caa]


def test_cover_art_archive_direct_when_lidarr_cache_fails(monkeypatch):
    def handler(r):
        if r.url.host == "images.lidarr.audio":
            raise httpx.ConnectTimeout("timed out", request=r)
        return httpx.Response(200, content=_jpeg(250, 250))

    caa = "https://coverartarchive.org/release-group/def/front-250"
    calls = _serve(monkeypatch, handler)
    assert asyncio.run(images.get_thumbnail(caa, images.THUMB_SIZE))
    assert calls[-1] == caa


def test_broken_source_is_negatively_cached(monkeypatch):
    calls = _serve(monkeypatch, lambda r: httpx.Response(200, content=b"not an image"))
    assert asyncio.run(images.get_thumbnail(SRC, images.THUMB_SIZE)) is None
    assert asyncio.run(images.get_thumbnail(SRC, images.THUMB_SIZE)) is None
    assert len(calls) == 1


def test_endpoint_serves_with_immutable_cache_and_rejects_unknown_keys(monkeypatch):
    calls = _serve(monkeypatch, lambda r: httpx.Response(200, content=_jpeg()))
    client = TestClient(main.app)
    url = images.proxied(SRC)
    ok = client.get(url)
    assert ok.status_code == 200 and ok.headers["content-type"] == "image/webp"
    assert "immutable" in ok.headers["cache-control"]
    assert client.get(url).status_code == 200 and len(calls) == 1   # served from disk
    assert client.get(f"/api/img/{'0' * 32}/320").status_code == 404
    assert client.get(f"/api/img/{_key(url)}/999").status_code == 404


def test_serializer_makes_absolute_urls_behind_trusted_proxy(monkeypatch):
    monkeypatch.setattr(config, "TRUST_PROXY", True)
    req = type("R", (), {})()
    req.url = httpx.URL("http://127.0.0.1:5056/api/search")
    req.headers = {"host": "127.0.0.1:5056", "x-forwarded-proto": "https",
                   "x-forwarded-host": "music.example.com"}
    images.request_base.set(main._public_base(req))
    out = SearchResult(type="album", foreignId="a", title="t", imageUrl=SRC).model_dump()
    assert out["imageUrl"].startswith("https://music.example.com/api/img/")
    row = RequestOut(id=1, type="album", foreignId="a", title="t", imageUrl=SRC,
                     status="pending", createdAt="2026-01-01").model_dump()
    assert row["imageUrl"].startswith("https://music.example.com/api/img/")


def _skyhook(monkeypatch, payload, status=200):
    calls = []
    real = _REAL_CLIENT

    def handler(r):
        calls.append(str(r.url))
        return httpx.Response(status, json=payload)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(lidarr.httpx, "AsyncClient",
                        lambda *a, **kw: real(*a, transport=transport, **kw))
    return calls


POSTER = "https://images.lidarr.audio/cache/https://assets.fanart.tv/fanart/am-poster.jpg"
SKY = {"images": [{"CoverType": "Banner", "Url": "https://images.lidarr.audio/b.jpg"},
                  {"CoverType": "Poster", "Url": POSTER}]}


def test_artist_image_prefers_poster_and_is_cached(monkeypatch):
    calls = _skyhook(monkeypatch, SKY)
    assert asyncio.run(lidarr.artist_image(MBID)) == POSTER
    assert asyncio.run(lidarr.artist_image(MBID)) == POSTER
    assert len(calls) == 1
    assert asyncio.run(lidarr.artist_image("../etc")) is None


def test_artist_image_miss_cached_and_errors_not_cached(monkeypatch):
    calls = _skyhook(monkeypatch, {"images": []})
    assert asyncio.run(lidarr.artist_image(MBID)) is None
    assert asyncio.run(lidarr.artist_image(MBID)) is None
    assert len(calls) == 1
    other = "0b2c2b5e-6a3d-4f1e-9c11-2f6a8d1e7c42"
    _skyhook(monkeypatch, {}, status=503)
    assert asyncio.run(lidarr.artist_image(other)) is None
    assert db.get_artist_image(other) is None


def test_recommendation_artists_get_library_or_metadata_photos(monkeypatch):
    lib_url = "https://images.lidarr.audio/cache/https://assets.fanart.tv/lib.jpg"

    async def _lib():
        return [{"foreignArtistId": "lib-1", "images": [
            {"coverType": "poster", "remoteUrl": lib_url}]}]

    monkeypatch.setattr(recommend, "_library_cached", _lib)
    _skyhook(monkeypatch, SKY)
    artists = [recommend.artist_result("lib-1", "Owned"), recommend.artist_result(MBID, "New")]
    asyncio.run(recommend._attach_images(artists))
    assert artists[0]["imageUrl"] == lib_url
    assert artists[1]["imageUrl"] == POSTER
