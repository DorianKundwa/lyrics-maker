"""Sending a finished video to the folder RepostFlow watches."""
import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app as app_module  # noqa: E402
import repost_export  # noqa: E402

JOB = "abcdef12-test"


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("LYRIC_REPOSTFLOW_DIR", str(tmp_path / "outbox"))
    monkeypatch.setattr(app_module, "OUTPUT_DIR", tmp_path / "outputs")
    monkeypatch.setattr(app_module, "_rerender_jobs", {})
    out = tmp_path / "outputs" / JOB
    out.mkdir(parents=True)
    (out / "lyrics_video.mp4").write_bytes(b"original")
    (out / "thumbnail.jpg").write_bytes(b"picture")
    os.utime(out / "lyrics_video.mp4", (1_000, 1_000))
    monkeypatch.setitem(app_module._jobs, JOB, {
        "status": "complete", "title": "My: Song?", "artist": "Some/Artist",
        "files": {"lyrics_video": str(out / "lyrics_video.mp4"),
                  "thumbnail": str(out / "thumbnail.jpg")},
    })
    return out


def _send():
    return TestClient(app_module.app).post(f"/api/repostflow/{JOB}")


def test_writes_video_thumbnail_and_details(job):
    body = _send().json()

    folder = Path(body["folder"])
    video = folder / body["file"]
    details = json.loads((folder / f"{video.stem}.repost.json").read_text(encoding="utf-8"))
    assert video.read_bytes() == b"original"
    assert (folder / details["thumbnail"]).read_bytes() == b"picture"
    assert details["title"] == "Some/Artist - My: Song? (Lyrics)"
    assert "My: Song?" in details["tags"]
    assert not list(folder.glob("*.part"))
    assert _send().json()["already"] is True
    assert len(list(folder.glob("*.mp4"))) == 1


def test_a_newer_rerender_is_the_one_sent(job):
    (job / "lyrics_video_corrected.mp4").write_bytes(b"corrected")

    body = _send().json()

    assert (Path(body["folder"]) / body["file"]).read_bytes() == b"corrected"


def test_waits_for_a_running_render_and_skips_a_failed_one(job):
    (job / "lyrics_video_corrected.mp4").write_bytes(b"half")
    app_module._rerender_jobs[f"{JOB}_rr"] = {"status": "running"}
    assert _send().status_code == 409

    app_module._rerender_jobs[f"{JOB}_rr"] = {"status": "error"}
    body = _send().json()
    assert (Path(body["folder"]) / body["file"]).read_bytes() == b"original"


def test_expired_or_unknown_jobs_are_refused(job):
    (job / "lyrics_video.mp4").unlink()

    assert _send().status_code == 410
    assert TestClient(app_module.app).post("/api/repostflow/nope").status_code == 404


def test_long_names_fit_youtubes_title_limit():
    assert len(repost_export.details("x" * 200, "y" * 50)["title"]) <= 100
