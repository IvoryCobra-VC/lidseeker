"""Image thumbnail proxy + disk cache.

Album and artist art comes from slow or heavy sources: Cover Art Archive
redirects twice through archive.org (1–2 s per image), and Lidarr's
images.lidarr.audio serves 1200 px originals (300–600 KB) for what the apps
draw as a ~52 dp thumbnail. So every image URL we hand to a client is
rewritten to `/api/img?...`: the backend fetches the original once, shrinks it
to a WebP thumbnail, keeps it on disk, and serves it with a one-year immutable
Cache-Control so clients never ask twice.

The URLs are HMAC-signed with the server's JWT secret (no auth header needed —
<img> tags and Coil can't send one), and only known image hosts are fetched,
re-checked on every redirect hop, so this is not an open proxy.
"""
from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import hmac
import io
import logging
import os
import time
from typing import Iterable, Optional
from urllib.parse import urlencode, urljoin, urlparse

import httpx

from . import config

log = logging.getLogger("lidseeker")

THUMB_SIZE = 320                 # px, longest side — sharp for a 52–100 dp tile at 3x
_ALLOWED_SIZES = {THUMB_SIZE, 640}
_MAX_SOURCE_BYTES = 15 * 1024 * 1024
_MAX_REDIRECTS = 5
_NEGATIVE_TTL = 600.0            # don't re-hammer a broken source for 10 min
_PRUNE_EVERY = 3600.0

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


def _sign(u: str, w: int) -> str:
    mac = hmac.new(config.JWT_SECRET.encode(), f"img|{w}|{u}".encode(), hashlib.sha256)
    return mac.hexdigest()[:32]


def _b64(url: str) -> str:
    return base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")


def _unb64(s: str) -> str:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode()


def proxied(url: Optional[str], size: int = THUMB_SIZE) -> Optional[str]:
    """The thumbnail URL clients should load for `url` (unchanged when the proxy
    is off, the URL is empty/relative, or its host isn't one we fetch)."""
    if not url or not enabled() or not url.startswith("http") or not host_allowed(url):
        return url
    u = _b64(url)
    path = "/api/img?" + urlencode({"u": u, "w": size, "s": _sign(u, size)})
    return request_base.get() + path


def decode(u: str, w: int, s: str) -> Optional[str]:
    """Verify a signed request → the original URL, or None if it's not ours."""
    if w not in _ALLOWED_SIZES or not hmac.compare_digest(_sign(u, w), s or ""):
        return None
    try:
        url = _unb64(u)
    except (ValueError, UnicodeDecodeError):
        return None
    return url if host_allowed(url) else None


def _path_for(url: str, w: int) -> str:
    key = hashlib.sha256(f"{w}|{url}".encode()).hexdigest()
    return os.path.join(_cache_dir(), key[:2], key + ".webp")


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


async def _download(url: str) -> bytes:
    """GET with manual redirects so every hop is re-checked against the allowlist."""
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
    path = _path_for(url, w)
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
                log.info("image proxy: couldn't fetch %s: %s", url, e)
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
