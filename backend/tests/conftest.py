import time

import pytest

from app import lidarr


@pytest.fixture(autouse=True)
def _fresh_empty_blocklist(monkeypatch):
    """Seed Lidarr's blocklist cache as fresh + empty so tests that drive
    /api/requests never reach a real Lidarr for it. Blocklist tests reset it."""
    monkeypatch.setattr(lidarr, "_blocklist_cache", (time.monotonic(), {}))
    monkeypatch.setattr(lidarr, "_blocklist_inflight", None)


@pytest.fixture(autouse=True)
def _no_network_side_effects(request, monkeypatch):
    """Artist-photo lookups and thumbnail pre-warming would reach the real
    metadata server / image CDNs from code paths many tests drive. Stub them
    unless a test is about them (test_images.py)."""
    if request.module.__name__.endswith("test_images"):
        return
    from app import images

    async def _no_images(mbids, concurrency=3):
        return {m: None for m in mbids}

    async def _no_warm(urls, concurrency=4):
        return 0

    monkeypatch.setattr(lidarr, "artist_images", _no_images)
    monkeypatch.setattr(images, "warm", _no_warm)
