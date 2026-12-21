"""Image thumbnail proxy + disk cache.

Album and artist art comes from slow or heavy sources: Cover Art Archive
redirects twice through archive.org (1–2 s per image), and Lidarr's
images.lidarr.audio serves 1200 px originals (300–600 KB) for what the apps
draw as a ~52 dp thumbnail. So every image URL we hand to a client is
rewritten to `/api/img?...`: the backend fetches the original once, shrinks it
to a WebP thumbnail, keeps it on disk, and serves it with a one-year immutable
Cache-Control so clients never ask twice.

A client never sends a URL: `/api/img/<key>/<size>` names an image by the hash
of a source URL the server itself registered when it put that image in an API
response (no auth header needed — <img> tags and Coil can't send one). Only
known image hosts are registered or fetched, re-checked on every redirect hop,
so this is not an open proxy.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import io
import logging
import os
import re
import time
from typing import Iterable, Optional
from urllib.parse import urljoin, urlparse

import httpx

from . import config

log = logging.getLogger("lidseeker")

THUMB_SIZE = 320                 # px, longest side — sharp for a 52–100 dp tile at 3x
_ALLOWED_SIZES = {THUMB_SIZE, 640}
_MAX_SOURCE_BYTES = 15 * 1024 * 1024
_MAX_REDIRECTS = 5
_NEGATIVE_TTL = 600.0            # don't re-hammer a broken source for 10 min
_PRUNE_EVERY = 3600.0
_KNOWN_MAX = 20000
_KEY_RE = re.compile(r"^[0-9a-f]{32}$")
# Cover Art Archive is often slow or unreachable over IPv4 and a lot of Docker
# networks have no IPv6, so its covers go through Lidarr's image cache first,
# which serves the same files. Direct is the fallback.
_CAA_MIRROR = "https://images.lidarr.audio/cache/"
_MIRROR_TIMEOUT = 8.0

# Hosts we'll fetch from (and follow redirects to). Subdomains match too, e.g.
# ia800000.us.archive.org behind coverartarchive.org.
_ALLOWED_HOSTS = (
    "images.lidarr.audio",
    "coverartarchive.org",
    "archive.org",
    "assets.fanart.tv",
    "theaudiodb.com",
)

# The externally visible base URL of the current request ("https://host"),
# set per request by the middleware in main.py so serialised image URLs are
# absolute — older app versions load whatever URL they're given.
request_base: contextvars.ContextVar[str] = contextvars.ContextVar("request_base", default="")

_http: Optional[httpx.AsyncClient] = None
_locks: dict[str, asyncio.Lock] = {}
_failed: dict[str, float] = {}
_known: dict[str, str] = {}      # key -> source URL, mirrored in SQLite
_last_prune = 0.0


def enabled() -> bool:
    return config.IMAGE_PROXY


def _cache_dir() -> str:
    return os.path.join(os.path.dirname(config.DB_PATH) or ".", "imgcache")


def host_allowed(url: str) -> bool:
    try:
        p = urlparse(url)
    except ValueError:
        return False
    host = (p.hostname or "").lower()
    return p.scheme in ("http", "https") and any(
        host == h or host.endswith("." + h) for h in _ALLOWED_HOSTS
    )


def key_for(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:32]


def proxied(url: Optional[str], size: int = THUMB_SIZE) -> Optional[str]:
    """The thumbnail URL clients should load for `url` (unchanged when the proxy
    is off, the URL is empty/relative, or its host isn't one we fetch).
    Registers the source so /api/img can resolve the key later."""
    if not url or not enabled() or not url.startswith("http") or not host_allowed(url):
        return url
    key = key_for(url)
    if key not in _known:
        from . import db  # local import: db imports config only, but keep it lazy
        try:
            db.put_image_source(key, url)
        except Exception:  # noqa: BLE001 — never fail a response over a thumbnail
            return url
        if len(_known) >= _KNOWN_MAX:
            _known.clear()
        _known[key] = url
    return f"{request_base.get()}/api/img/{key}/{size}"


def source_for(key: str) -> Optional[str]:
    """The registered source URL for a thumbnail key, or None if we never issued it."""
    if not _KEY_RE.match(key or ""):
        return None
    url = _known.get(key)
    if url is None:
        from . import db
        url = db.get_image_source(key)
    return url if url and host_allowed(url) else None


def size_ok(w: int) -> bool:
    return w in _ALLOWED_SIZES


def cached_path(key: str, w: int) -> str:
    """Where a thumbnail lives on disk — always inside the cache directory."""
    base = os.path.realpath(_cache_dir())
    path = os.path.realpath(os.path.join(base, key[:2], f"{key}-{int(w)}.webp"))
    if not path.startswith(base + os.sep):
        raise ValueError("thumbnail path escapes the cache directory")
    return path


async def thumbnail_for_key(key: str, w: int) -> Optional[str]:
    """Path of the thumbnail an API response linked to (fetching it on first
    use), or None for an unknown key / unsupported size / unavailable image.
    The key only selects a URL the server registered; the file name is
    re-derived from that URL, never taken from the request."""
    if not size_ok(w):
        return None
    url = source_for(key)
    if not url:
        return None
    return await get_thumbnail(url, w)


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=5.0), follow_redirects=False,
            headers={"User-Agent": config.MUSICBRAINZ_USER_AGENT},
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
        )
    return _http


async def aclose() -> None:
    global _http
    if _http is not None:
        await _http.aclose()
        _http = None


async def _download(url: str, mirror: bool = True) -> bytes:
    """GET with manual redirects so every hop is re-checked against the allowlist."""
    if mirror and (urlparse(url).hostname or "").lower() == "coverartarchive.org":
        try:
            return await asyncio.wait_for(_download(_CAA_MIRROR + url, mirror=False),
                                          _MIRROR_TIMEOUT)
        except Exception:  # noqa: BLE001 — the mirror is best effort, try direct
            pass
    for _ in range(_MAX_REDIRECTS + 1):
        if not host_allowed(url):
            raise ValueError("image host not allowed")
        async with _client().stream("GET", url) as r:
            if r.is_redirect:
                url = urljoin(url, r.headers.get("location", ""))
                continue
            r.raise_for_status()
            chunks, total = [], 0
            async for chunk in r.aiter_bytes():
                total += len(chunk)
                if total > _MAX_SOURCE_BYTES:
                    raise ValueError("image too large")
                chunks.append(chunk)
            return b"".join(chunks)
    raise ValueError("too many redirects")


def _thumbnail(data: bytes, w: int) -> bytes:
    from PIL import Image  # imported lazily: only the proxy needs Pillow

    with Image.open(io.BytesIO(data)) as im:
        im.draft("RGB", (w, w))          # fast JPEG downscale on decode
        im = im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB")
        im.thumbnail((w, w), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        im.save(out, "WEBP", quality=80, method=4)
        return out.getvalue()


def _write_atomic(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


async def get_thumbnail(url: str, w: int) -> Optional[str]:
    """Path of the cached thumbnail for `url`, fetching + resizing it on first
    use. None if the source can't be fetched or decoded."""
    key = key_for(url)
    path = cached_path(key, w)
    if os.path.isfile(path):
        try:
            os.utime(path)               # recency for the size-cap pruning
        except OSError:
            pass
        return path
    failed_at = _failed.get(path)
    if failed_at and time.monotonic() - failed_at < _NEGATIVE_TTL:
        return None
    lock = _locks.setdefault(path, asyncio.Lock())
    try:
        async with lock:
            if os.path.isfile(path):     # another request just made it
                return path
            try:
                data = await _download(url)
                thumb = await asyncio.to_thread(_thumbnail, data, w)
                await asyncio.to_thread(_write_atomic, path, thumb)
            except Exception as e:  # noqa: BLE001 — any failure = no image, placeholder
                log.info("image proxy: couldn't fetch image %s: %s", key, type(e).__name__)
                _failed[path] = time.monotonic()
                if len(_failed) > 2048:
                    _failed.clear()
                return None
            _maybe_prune()
            return path
    finally:
        if not lock.locked():
            _locks.pop(path, None)


async def warm(urls: Iterable[Optional[str]], concurrency: int = 4) -> int:
    """Pre-fetch thumbnails in the background (e.g. the For you list) so the
    first look is instant. Returns how many are cached afterwards."""
    if not enabled():
        return 0
    todo = list(dict.fromkeys(u for u in urls if u and host_allowed(u)))
    sem = asyncio.Semaphore(concurrency)

    async def one(u: str) -> bool:
        async with sem:
            return await get_thumbnail(u, THUMB_SIZE) is not None

    results = await asyncio.gather(*(one(u) for u in todo))
    return sum(results)


def _maybe_prune() -> None:
    """Keep the cache under IMAGE_CACHE_MB, dropping least-recently-used first."""
    global _last_prune
    now = time.monotonic()
    if now - _last_prune < _PRUNE_EVERY:
        return
    _last_prune = now
    limit = config.IMAGE_CACHE_MB * 1024 * 1024
    files = []
    total = 0
    for root, _dirs, names in os.walk(_cache_dir()):
        for n in names:
            p = os.path.join(root, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            files.append((st.st_mtime, st.st_size, p))
            total += st.st_size
    if total <= limit:
        return
    for _mtime, size, p in sorted(files):
        try:
            os.remove(p)
        except OSError:
            continue
        total -= size
        if total <= limit * 0.9:
            break
