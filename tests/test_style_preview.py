"""The style picker's sample render: cache keys, atomic publishing, serving."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402
import previews  # noqa: E402
import processor  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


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
        calls.append({"bg": bg, "out": Path(out_path), **kwargs})
        Path(out_path).write_bytes(b"mp4" * 2000)
        return Path(out_path)

    monkeypatch.setattr(app.proc, "render_style_preview", fake_render)
    return calls


client = TestClient(app.app)


def _body(**overrides):
    body = {
        "lyric_style": "vhs",
        "font_name": "Consolas",
        "font_size": 72,
        "active_color": "#FFFFFF",
        "upcoming_color": "#FF3C64",
        "sung_color": "#FFFFFF",
        "word_highlight": True,
        "style_options": {"chroma": 5},
    }
    body.update(overrides)
    return body


def _clip_path(preview_env, url):
    return preview_env / "v1" / Path(url).name


def test_first_request_renders_and_second_is_cached(preview_env, rendered):
    first = client.post("/api/style_preview", json=_body())
    assert first.status_code == 200
    assert first.json()["cached"] is False
    assert first.json()["url"].startswith("/api/style_preview/v1-")
    assert len(rendered) == 1

    path = _clip_path(preview_env, first.json()["url"])
    assert path.is_file()
    assert path.read_bytes().startswith(b"mp4")

    second = client.post("/api/style_preview", json=_body())
    assert second.json() == {"url": first.json()["url"], "cached": True}
    assert len(rendered) == 1


def test_failed_render_publishes_nothing_and_retries(preview_env, monkeypatch):
    def boom(bg, out_path, **kwargs):
        # A real ffmpeg failure leaves a partial file at the output path.
        Path(out_path).write_bytes(b"partial")
        raise RuntimeError("ffmpeg exploded")

    monkeypatch.setattr(app.proc, "render_style_preview", boom)
    failed = client.post("/api/style_preview", json=_body())
    assert failed.status_code == 500
    assert failed.json()["error"] == "Preview render failed."
    assert list((preview_env / "v1").glob("*.mp4")) == []
    assert list((preview_env / "tmp").glob("*.mp4")) == []

    def ok(bg, out_path, **kwargs):
        Path(out_path).write_bytes(b"mp4" * 2000)
        return Path(out_path)

    monkeypatch.setattr(app.proc, "render_style_preview", ok)
    retried = client.post("/api/style_preview", json=_body())
    assert retried.status_code == 200
    assert retried.json()["cached"] is False
    assert _clip_path(preview_env, retried.json()["url"]).is_file()


def test_tiny_or_truncated_cache_files_are_ignored(preview_env, rendered):
    first = client.post("/api/style_preview", json=_body()).json()
    path = _clip_path(preview_env, first["url"])
    path.write_bytes(b"x" * 10)  # junk left by a crash, or a truncated clip

    again = client.post("/api/style_preview", json=_body())
    assert again.json()["cached"] is False
    assert len(rendered) == 2
    assert path.stat().st_size > 4096


def test_cache_key_covers_options_font_and_colours(preview_env, rendered):
    urls = {
        client.post("/api/style_preview", json=_body()).json()["url"],
        client.post("/api/style_preview", json=_body(style_options={"chroma": 1})).json()["url"],
        client.post("/api/style_preview", json=_body(font_name="Arial")).json()["url"],
        client.post("/api/style_preview", json=_body(upcoming_color="#00FF00")).json()["url"],
    }
    assert len(urls) == 4
    assert len(rendered) == 4


def test_out_of_range_options_share_the_clamped_key(preview_env, rendered):
    low = client.post("/api/style_preview", json=_body(style_options={"chroma": -99})).json()
    high = client.post("/api/style_preview", json=_body(style_options={"chroma": 0})).json()
    assert low["url"] == high["url"]


def test_unknown_style_falls_back_to_classic(preview_env, rendered):
    response = client.post("/api/style_preview", json=_body(lyric_style="nope"))
    assert response.status_code == 200
    assert rendered[0]["lyric_style"] == "classic"


def test_font_names_are_stripped_before_rendering(preview_env, rendered):
    client.post("/api/style_preview", json=_body(font_name="Evil,Bold\r\n{header}"))
    assert rendered[0]["font_name"] == "EvilBoldheader"


def test_colour_values_are_validated(preview_env, rendered):
    client.post("/api/style_preview", json=_body(active_color="javascript:alert(1)"))
    assert rendered[0]["active_color"] == "#FFFFFF"


def test_malformed_options_are_rejected(preview_env, rendered):
    response = client.post("/api/style_preview", json=_body(style_options="{broken"))
    assert response.status_code == 400
    assert "Style options" in response.json()["error"]
    assert rendered == []


def test_invalid_bodies_are_rejected(preview_env, rendered):
    assert client.post("/api/style_preview",
                       content=b"not json",
                       headers={"Content-Type": "application/json"}).status_code == 400
    assert client.post("/api/style_preview", json=[1, 2, 3]).status_code == 400


def test_cached_file_is_served_with_long_lived_headers(preview_env, rendered):
    url = client.post("/api/style_preview", json=_body()).json()["url"]
    response = client.get(url)
    assert response.status_code == 200
    assert response.headers["content-type"] == "video/mp4"
    assert "immutable" in response.headers["cache-control"]


@pytest.mark.parametrize("bad", [
    "../secret.mp4",
    "abc.mp4",
    "0" * 20 + ".mp4",
    "v1-" + "0" * 20 + ".mp4",          # well-formed but never rendered
    "v1-../../../x.mp4",
    "..%2F..%2Fx.mp4",
])
def test_bad_preview_names_are_not_served(preview_env, bad):
    assert client.get(f"/api/style_preview/{bad}").status_code == 404


def test_queue_cap_rejects_extra_renders(preview_env, rendered, monkeypatch):
    monkeypatch.setattr(previews, "_PREVIEW_MAX_QUEUED", 2)
    monkeypatch.setattr(previews, "_preview_waiting", 2)
    response = client.post("/api/style_preview", json=_body())
    assert response.status_code == 429
    assert "queued" in response.json()["error"]
    assert rendered == []


def test_pruning_removes_scratch_old_versions_and_excess(preview_env, monkeypatch):
    monkeypatch.setattr(previews, "_PREVIEW_MAX_FILES", 3)

    tmp_dir = preview_env / "tmp"
    tmp_dir.mkdir()
    stale = tmp_dir / "old.mp4"
    stale.write_bytes(b"x")
    os.utime(stale, (1_000, 1_000))
    fresh = tmp_dir / "new.mp4"
    fresh.write_bytes(b"x")
    os.utime(fresh, (9_900, 9_900))

    old_version = preview_env / "v0"
    old_version.mkdir()
    (old_version / "a.mp4").write_bytes(b"mp4" * 2000)

    orphan = preview_env / "orphan.ass"
    orphan.write_bytes(b"x")
    os.utime(orphan, (1_000, 1_000))

    version = preview_env / "v1"
    version.mkdir()
    for index in range(5):
        path = version / f"v1-{index:020x}.mp4"
        path.write_bytes(b"mp4" * 2000)
        os.utime(path, (9_000 + index, 9_000 + index))

    previews._prune_style_previews(now=10_000)

    assert not stale.exists()
    assert fresh.exists()
    assert not old_version.exists()
    assert not orphan.exists()
    assert {path.name for path in version.glob("*.mp4")} == {
        f"v1-{index:020x}.mp4" for index in (2, 3, 4)
    }


def test_pruning_clears_the_legacy_flat_layout(preview_env):
    legacy_clip = preview_env / "abc123.mp4"
    legacy_clip.write_bytes(b"mp4" * 2000)
    legacy_bg = preview_env / "_sample_bg.jpg"
    legacy_bg.write_bytes(b"img")

    previews._prune_style_previews(now=2_000)

    assert not legacy_clip.exists()
    assert not legacy_bg.exists()


def test_pruning_drops_tiny_junk_clips(preview_env):
    version = preview_env / "v1"
    version.mkdir()
    junk = version / ("v1-" + "a" * 20 + ".mp4")
    junk.write_bytes(b"x")

    previews._prune_style_previews(now=2_000)

    assert not junk.exists()


def test_key_is_stable_and_versioned():
    payload = {"style": "classic", "font": "Arial", "size": 72}
    assert previews._style_preview_key(payload) == previews._style_preview_key(dict(payload))
    assert re.fullmatch(r"[0-9a-f]{20}", previews._style_preview_key(payload))


def test_backdrop_is_valid_and_rebuilt_when_corrupt(tmp_path, monkeypatch):
    from PIL import Image

    monkeypatch.setattr(previews, "PREVIEW_DIR", tmp_path)
    bg = previews._preview_assets()
    assert bg == tmp_path / "_assets" / "sample_bg.jpg"
    with Image.open(bg) as image:
        image.verify()

    bg.write_bytes(b"not a jpeg")
    rebuilt = previews._preview_assets()
    assert rebuilt == bg
    with Image.open(bg) as image:
        image.verify()
    # The generation scratch file is moved into place, never left behind.
    assert list((tmp_path / "_assets").glob("sample_bg.*.jpg")) == []


def test_render_uses_the_sample_lines_and_a_fast_720p_encode(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, **kwargs):
        vf = cmd[cmd.index("-vf") + 1]
        match = re.search(r"subtitles='([^']+)'", vf)
        # ffmpeg escapes the Windows drive colon as \:
        ass_path = match.group(1).replace("\\:", ":") if match else ""
        seen["ass"] = Path(ass_path).read_text(encoding="utf-8") if ass_path else ""
        seen["cmd"] = cmd
        Path(cmd[-1]).write_bytes(b"mp4")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(processor.subprocess, "run", fake_run)
    bg = tmp_path / "bg.jpg"
    bg.write_bytes(b"img")
    out = processor.render_style_preview(
        bg, tmp_path / "clip.mp4", lyric_style="classic",
        style_options={"uppercase": True},
    )

    assert out.is_file()
    visible = re.sub(r"\{\\[^}]*\}", "", seen["ass"])
    assert "THIS IS HOW YOUR LYRICS WILL LOOK" in visible
    assert "1280:720" in seen["cmd"][seen["cmd"].index("-vf") + 1]
    assert "-an" in seen["cmd"]
    assert seen["cmd"][-1].endswith("clip.mp4")
    assert not (tmp_path / "clip.ass").exists()  # scratch subtitle removed


def test_render_removes_a_partial_file_when_ffmpeg_fails(monkeypatch, tmp_path):
    def fake_run(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"partial")
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(processor.subprocess, "run", fake_run)
    bg = tmp_path / "bg.jpg"
    bg.write_bytes(b"img")
    out = tmp_path / "clip.mp4"

    with pytest.raises(subprocess.CalledProcessError):
        processor.render_style_preview(bg, out)

    assert not out.exists()
    assert not (tmp_path / "clip.ass").exists()


def test_picker_markup_is_accessible():
    html = "".join((ROOT / "static" / name).read_text(encoding="utf-8")
                   for name in ("index.html", "app.js", "app.css"))
    assert 'aria-live="polite"' in html
    assert 'aria-label="Sample render of the selected lyric style"' in html
    assert 'role="group"' in html
    assert "addEventListener('keydown'" in html
    assert '.style-card input[type="radio"] { display: none; }' not in html
