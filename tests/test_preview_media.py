"""Custom-background samples: upload, hashing, cache keys and pruning."""
import io
import os
import sys
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402
import previews  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app.app)


def _jpeg(color=(40, 80, 160), size=(640, 360)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "JPEG")
    return buffer.getvalue()


@pytest.fixture
def preview_env(tmp_path, monkeypatch):
    monkeypatch.setattr(previews, "PREVIEW_DIR", tmp_path)
    monkeypatch.setattr(previews, "_preview_locks", {})
    monkeypatch.setattr(previews, "_preview_waiting", 0)
    monkeypatch.setattr(previews, "_preview_pruned", False)
    bg = tmp_path / "_assets" / "sample_bg.jpg"
    bg.parent.mkdir(parents=True)
    bg.write_bytes(b"img")
    monkeypatch.setattr(previews, "_preview_assets", lambda: bg)
    return tmp_path


@pytest.fixture
def rendered(monkeypatch, preview_env):
    calls = []

    def fake_render(bg, out_path, **kwargs):
        calls.append({"bg": Path(bg), "out": Path(out_path), **kwargs})
        Path(out_path).write_bytes(b"mp4" * 2000)
        return Path(out_path)

    monkeypatch.setattr(app.proc, "render_style_preview", fake_render)
    return calls


def _body(**overrides):
    body = {
        "lyric_style": "classic",
        "font_name": "Arial",
        "font_size": 72,
        "active_color": "#FFFFFF",
        "upcoming_color": "#FF0000",
        "sung_color": "#FFFFFF",
        "word_highlight": True,
        "style_options": {},
    }
    body.update(overrides)
    return body


def test_upload_is_content_addressed_and_normalised(preview_env):
    data = _jpeg()
    first = client.post("/api/style_preview/media",
                        files={"file": ("bg.jpg", data, "image/jpeg")})
    assert first.status_code == 200
    digest = first.json()["hash"]
    assert len(digest) == 12

    stored = preview_env / "_media" / f"{digest}.jpg"
    assert stored.is_file()
    with Image.open(stored) as image:
        assert image.size == (1920, 1080)

    again = client.post("/api/style_preview/media",
                        files={"file": ("other.jpg", data, "image/jpeg")})
    assert again.json()["hash"] == digest       # same bytes, same entry
    assert len(list((preview_env / "_media").glob("*.jpg"))) == 1


def test_upload_rejects_non_images_and_oversized_files(preview_env, monkeypatch):
    bad = client.post("/api/style_preview/media",
                      files={"file": ("notes.txt", b"hello", "text/plain")})
    assert bad.status_code == 400

    monkeypatch.setattr(previews, "_PREVIEW_MEDIA_MAX", 100)
    huge = client.post("/api/style_preview/media",
                       files={"file": ("big.jpg", b"x" * 200, "image/jpeg")})
    assert huge.status_code == 413


def test_media_is_used_for_the_render_and_shares_no_key(preview_env, rendered):
    digest = client.post("/api/style_preview/media",
                         files={"file": ("bg.jpg", _jpeg(), "image/jpeg")}).json()["hash"]

    default = client.post("/api/style_preview", json=_body()).json()
    custom = client.post("/api/style_preview", json=_body(media_hash=digest)).json()

    assert custom["url"] != default["url"]
    assert rendered[-1]["bg"] == preview_env / "_media" / f"{digest}.jpg"
    assert rendered[0]["bg"] != rendered[-1]["bg"]

    cached = client.post("/api/style_preview", json=_body(media_hash=digest)).json()
    assert cached == {"url": custom["url"], "cached": True}


def test_unknown_media_hash_is_rejected(preview_env, rendered):
    assert client.post("/api/style_preview", json=_body(media_hash="../x")).status_code == 400
    assert client.post("/api/style_preview", json=_body(media_hash="abcdef123456")).status_code == 400
    assert rendered == []


def test_media_pruning_keeps_the_newest(preview_env, monkeypatch):
    monkeypatch.setattr(previews, "_PREVIEW_MEDIA_FILES", 2)
    media = preview_env / "_media"
    media.mkdir()
    for index in range(4):
        path = media / f"{index:012x}.jpg"
        path.write_bytes(b"jpg")
        os.utime(path, (1_000 + index, 1_000 + index))

    previews._prune_style_previews(now=2_000)

    assert {path.name for path in media.glob("*.jpg")} == {"000000000002.jpg", "000000000003.jpg"}
