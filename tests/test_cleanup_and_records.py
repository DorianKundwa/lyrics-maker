"""Regressions: cleanup, re-render record persistence and download-all."""
import io
import os
import sys
import time
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app.app)


@pytest.fixture
def align(tmp_path, monkeypatch):
    folder = tmp_path / "alignments"
    folder.mkdir()
    monkeypatch.setattr(app, "ALIGN_DIR", folder)
    monkeypatch.setattr(app, "JOBS_STORE", folder / "_jobs_store.json")
    monkeypatch.setattr(app, "SETTINGS_STORE", folder / "_settings.json")
    monkeypatch.setattr(app, "BASE_DIR", tmp_path)
    monkeypatch.setattr(app, "OUTPUT_DIR", tmp_path / "outputs")
    monkeypatch.setattr(app, "_jobs", {})
    monkeypatch.setattr(app, "_rerender_jobs", {})
    return folder


def _old(path: Path) -> Path:
    path.write_text("{}", encoding="utf-8")
    stamp = time.time() - app.ALIGNMENT_RETENTION_SECONDS - 60
    os.utime(path, (stamp, stamp))
    return path


def test_cleanup_keeps_app_state_and_files_of_a_recently_edited_job(align):
    settings = _old(align / "_settings.json")
    original = _old(align / "song_alignment.json")
    (align / "song_alignment_corrected.json").write_text("{}", encoding="utf-8")
    stale = _old(align / "gone_alignment.json")

    app._cleanup_old_alignments()

    assert settings.exists() and original.exists()
    assert not stale.exists()


def test_rerender_records_survive_a_restart(align, monkeypatch):
    app._rerender_jobs.update({
        "a_rs": {"status": "complete", "output_path": "x.mp4"},
        "b_rr": {"status": "running"},
    })
    app._persist_rerender_jobs()
    monkeypatch.setattr(app, "_rerender_jobs", {})

    app._load_rerender_store()

    assert app._rerender_jobs["a_rs"]["status"] == "complete"
    assert app._rerender_jobs["b_rr"]["status"] == "error"


def test_download_all_includes_the_restyled_video(align):
    out = app.OUTPUT_DIR / "job"
    out.mkdir(parents=True)
    for name in ("lyrics_video.mp4", "lyrics_video_restyled.mp4"):
        (out / name).write_bytes(b"mp4")
    app._jobs["job"] = {"status": "complete",
                        "files": {"lyrics_video": str(out / "lyrics_video.mp4")}}

    response = client.get("/api/jobs/job/download-all")

    names = zipfile.ZipFile(io.BytesIO(response.content)).namelist()
    assert "lyrics_video_restyled.mp4" in names
