"""Shared test setup."""
import os

# FastAPI's TestClient sends "Host: testserver", which the app would refuse.
os.environ.setdefault("LYRIC_ALLOWED_HOSTS", "testserver")
