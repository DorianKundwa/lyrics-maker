"""Shared test setup."""
import os

# FastAPI's TestClient sends "Host: testserver", which the app would refuse.
os.environ.setdefault("LYRIC_ALLOWED_HOSTS", "testserver")

import pytest

import resources
import stem_separator


@pytest.fixture(autouse=True)
def _enough_memory(monkeypatch):
    """Tests must not depend on how much RAM this computer happens to have free."""
    monkeypatch.setattr(resources, "free_gb", lambda: 16.0)


@pytest.fixture(autouse=True)
def _private_stem_cache(monkeypatch, tmp_path_factory):
    """Never read or fill this computer's real cache of separated songs."""
    monkeypatch.setattr(stem_separator, "_STEM_CACHE", tmp_path_factory.mktemp("stems"))
