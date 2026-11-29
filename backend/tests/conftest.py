import time

import pytest

from app import lidarr


@pytest.fixture(autouse=True)
def _fresh_empty_blocklist(monkeypatch):
    """Seed Lidarr's blocklist cache as fresh + empty so tests that drive
    /api/requests never reach a real Lidarr for it. Blocklist tests reset it."""
    monkeypatch.setattr(lidarr, "_blocklist_cache", (time.monotonic(), {}))
    monkeypatch.setattr(lidarr, "_blocklist_inflight", None)
