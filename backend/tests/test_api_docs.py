"""API_DOCS=false must remove the unauthenticated docs and schema."""
import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize(("value", "expected"), [("true", True), ("false", False)])
def test_api_docs_switch(tmp_path, value, expected):
    # The routes are fixed when the app is created, so check in a fresh process.
    code = (
        "from app.main import app;"
        "print(sorted({'/docs', '/redoc', '/openapi.json'} & {getattr(r, 'path', '') for r in app.routes}))"
    )
    env = {**os.environ, "API_DOCS": value, "DB_PATH": str(tmp_path / "lidseeker.db")}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    routes = ["/docs", "/openapi.json", "/redoc"] if expected else []
    assert out.stdout.strip().splitlines()[-1] == str(routes)
