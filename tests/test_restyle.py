"""Batch restyle: eligibility, overrides and downloads for finished jobs."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app.app)

SEGMENTS = [{"start": 0.0, "end": 1.0, "text": "hello",
             "words": [{"start": 0.0, "end": 1.0, "text": "hello"}]}]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "ALIGN_DIR", tmp_path / "alignments")
    (tmp_path / "alignments").mkdir()
    monkeypatch.setattr(app, "_jobs", {})
    monkeypatch.setattr(app, "_rerender_jobs", {})
    return tmp_path


@pytest.fixture
def reruns(monkeypatch):
    calls = []

    async def fake(rerender_id, align_data, output_name="lyrics_video_corrected.mp4",
                   download_url=None):
        calls.append({"id": rerender_id, "data": align_data,
                      "output_name": output_name, "download_url": download_url})
        out = Path(align_data["out_dir"]) / output_name
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"mp4" * 2000)
        app._rerender_jobs[rerender_id] = {
            "status": "complete", "progress": 100, "output_path": str(out),
            "download_url": download_url,
        }

    monkeypatch.setattr(app, "_run_rerender", fake)
    return calls


def _job(env, status="complete", with_alignment=True, style="classic"):
    job_id = app._new_job_id("Artist", "Song")
    out_dir = env / "outputs" / job_id
    out_dir.mkdir(parents=True)
    (out_dir / "lyrics_video.mp4").write_bytes(b"original")
    app._jobs[job_id] = {
        "status": status, "title": "Song", "artist": "Artist",
        "files": {"lyrics_video": str(out_dir / "lyrics_video.mp4")},
    }
    if with_alignment:
        payload = {
            "segments": SEGMENTS,
            "lyric_style": style,
            "style_options": {},
            "font_name": "Arial",
            "active_color": "#FFFFFF",
            "out_dir": str(out_dir),
            "bg_path": str(env / "bg.jpg"),
            "audio_path": str(env / "audio.mp3"),
        }
        (env / "alignments" / f"{job_id}_alignment.json").write_text(
            json.dumps(payload), encoding="utf-8")
    return job_id, out_dir


def test_restyle_queues_a_finished_job(env, reruns):
    job_id, out_dir = _job(env)

    response = client.post("/api/jobs/restyle", json={
        "job_ids": [job_id],
        "lyric_style": "vhs",
        "style_options": {"chroma": 99},
    })
    assert response.status_code == 200
    assert response.json()["queued"] == [job_id]

    assert len(reruns) == 1
    call = reruns[0]
    assert call["id"] == f"{job_id}_rs"
    assert call["output_name"] == "lyrics_video_restyled.mp4"
    assert call["data"]["lyric_style"] == "vhs"
    assert call["data"]["style_options"]["chroma"] == 8
    # The original render is untouched.
    assert (out_dir / "lyrics_video.mp4").read_bytes() == b"original"


def test_ineligible_jobs_are_skipped_with_reasons(env, reruns):
    queued, _ = _job(env, status="queued")
    no_align, _ = _job(env, with_alignment=False)

    response = client.post("/api/jobs/restyle", json={
        "job_ids": [queued, no_align, "not-a-job", "artist_song_deadbeef"],
        "lyric_style": "classic",
    })
    assert response.status_code == 400
    data = response.json()
    assert data["queued"] == []
    reasons = {item["job_id"]: item["reason"] for item in data["skipped"]}
    assert "finished" in reasons[queued]
    assert "alignment" in reasons[no_align]
    assert reasons["artist_song_deadbeef"] == "Unknown job."
    assert reruns == []


def test_style_is_validated(env, reruns):
    job_id, _ = _job(env)
    assert client.post("/api/jobs/restyle", json={
        "job_ids": [job_id], "lyric_style": "not-a-style"}).status_code == 400
    assert client.post("/api/jobs/restyle", json={"job_ids": []}).status_code == 400
    assert reruns == []


def test_batch_cap(env, reruns):
    job_id, _ = _job(env)
    response = client.post("/api/jobs/restyle", json={
        "job_ids": [job_id] * (app._RESTYLE_MAX + 1), "lyric_style": "classic"})
    assert response.status_code == 400
    assert "at most" in response.json()["error"]


def test_download_needs_a_completed_restyle(env, reruns):
    job_id, _ = _job(env)
    assert client.get(f"/api/download_restyled/{job_id}").status_code == 404

    client.post("/api/jobs/restyle", json={"job_ids": [job_id], "lyric_style": "classic"})
    response = client.get(f"/api/download_restyled/{job_id}")
    assert response.status_code == 200
    assert response.headers["content-type"] == "video/mp4"
    assert response.headers["content-disposition"].endswith("lyrics_video_restyled.mp4\"")


def test_jobs_listing_marks_restyled_jobs(env, reruns):
    job_id, _ = _job(env)
    client.post("/api/jobs/restyle", json={"job_ids": [job_id], "lyric_style": "classic"})
    jobs = client.get("/api/jobs").json()["jobs"]
    assert jobs[job_id]["restyled"] is True


def test_restyled_job_cannot_be_queued_twice(env, reruns):
    job_id, _ = _job(env)
    app._rerender_jobs[f"{job_id}_rs"] = {"status": "running"}
    response = client.post("/api/jobs/restyle", json={
        "job_ids": [job_id], "lyric_style": "classic"})
    assert response.status_code == 400
    assert "Already restyling" in response.json()["skipped"][0]["reason"]
