"""The optional instrumental video, and the stem work it makes unnecessary."""
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

TIMED_LRC = "[00:01.00]one\n[00:02.50]two\n"


def _stub_stages(monkeypatch, calls):
    """Replace the heavy stages with recorders that write placeholder files."""
    def thumb(*args, **kwargs):
        calls.append("thumbnail")

    def instrumental(bg, audio, out, *rest):
        calls.append("instrumental")
        Path(out).write_bytes(b"mp4")

    def lyrics(bg, audio, vocals, lyrics_path, out, *rest, **kwargs):
        calls.append("lyrics")
        Path(out).write_bytes(b"mp4")
        return []

    def separate(audio, engine, out_dir, warnings=None, quality="standard"):
        calls.append("separation")
        return str(Path(out_dir) / "vocals.wav"), str(Path(out_dir) / "inst.wav")

    import stem_separator

    monkeypatch.setattr(stem_separator, "separate_audio", separate)
    monkeypatch.setattr(app.proc, "generate_thumbnail", thumb)
    monkeypatch.setattr(app.proc, "generate_instrumental_video", instrumental)
    monkeypatch.setattr(app.proc, "generate_lyrics_video", lyrics)
    monkeypatch.setattr(app, "_persist_jobs", lambda: None)
    monkeypatch.setattr(app, "_save_jobs_store", lambda: None)
    monkeypatch.setattr(app, "_save_alignment_for_editor", lambda *a, **k: None)


def _prepare(tmp_path, monkeypatch, *, lyrics_text, jid="opt-job"):
    monkeypatch.setattr(app, "_gate", None)
    monkeypatch.setattr(app, "_gate_loop", None)
    out_dir = tmp_path / jid
    out_dir.mkdir()
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"audio")
    lyrics = tmp_path / "lyrics.lrc" if lyrics_text.startswith("[") else tmp_path / "lyrics.txt"
    lyrics.write_text(lyrics_text, encoding="utf-8")
    bg = tmp_path / "bg.jpg"
    bg.write_bytes(b"img")
    monkeypatch.setattr(app, "_jobs", {
        jid: {
            "status": "queued", "step": "Queued", "progress": 0,
            "params": {}, "files": {}, "queued_at": 1.0, "attempts": 1,
        },
    })
    return jid, audio, lyrics, bg, out_dir


def _render(jid, audio, lyrics, bg, out_dir, **kwargs):
    asyncio.run(app._run_job(
        jid, str(audio), str(lyrics), str(bg), None, out_dir,
        "Song", "Artist", **kwargs,
    ))
    return app._jobs[jid]


def test_instrumental_is_skipped_and_its_stage_never_runs(monkeypatch, tmp_path):
    calls: list[str] = []
    _stub_stages(monkeypatch, calls)
    jid, audio, lyrics, bg, out_dir = _prepare(
        tmp_path, monkeypatch, lyrics_text="one\ntwo\n",
    )

    job = _render(jid, audio, lyrics, bg, out_dir, render_instrumental=False)

    assert job["status"] == "complete"
    assert "instrumental" not in calls
    assert "instrumental" not in job["files"]
    assert not (out_dir / "instrumental.mp4").exists()
    assert set(job["files"]) >= {"lyrics_video", "thumbnail"}


def test_instrumental_still_renders_by_default(monkeypatch, tmp_path):
    calls: list[str] = []
    _stub_stages(monkeypatch, calls)
    jid, audio, lyrics, bg, out_dir = _prepare(
        tmp_path, monkeypatch, lyrics_text="one\ntwo\n",
    )

    job = _render(jid, audio, lyrics, bg, out_dir)

    assert job["status"] == "complete"
    assert "instrumental" in calls
    assert "instrumental" in job["files"]


def test_timed_lyrics_without_instrumental_skip_stem_separation(monkeypatch, tmp_path):
    calls: list[str] = []
    _stub_stages(monkeypatch, calls)
    jid, audio, lyrics, bg, out_dir = _prepare(
        tmp_path, monkeypatch, lyrics_text=TIMED_LRC,
    )

    job = _render(jid, audio, lyrics, bg, out_dir, render_instrumental=False)

    assert job["status"] == "complete"
    assert "separation" not in calls, "nothing reads the stems, so they must not be made"


def test_untimed_lyrics_still_separate_stems_for_alignment(monkeypatch, tmp_path):
    calls: list[str] = []
    _stub_stages(monkeypatch, calls)
    jid, audio, lyrics, bg, out_dir = _prepare(
        tmp_path, monkeypatch, lyrics_text="one\ntwo\n",
    )

    _render(jid, audio, lyrics, bg, out_dir, render_instrumental=False)

    assert "separation" in calls, "alignment needs the vocal stem"


def test_resumed_job_keeps_skipping_the_instrumental(monkeypatch, tmp_path):
    calls: list[str] = []
    _stub_stages(monkeypatch, calls)
    jid, audio, lyrics, bg, out_dir = _prepare(tmp_path, monkeypatch, lyrics_text=TIMED_LRC)

    # Stems left behind by the attempt that was stopped mid-render.
    stems = tmp_path / "stems"
    stems.mkdir()
    (stems / "vocals.wav").write_bytes(b"vocals")
    (stems / "inst.wav").write_bytes(b"inst")
    app._jobs[jid].update({
        "status": "error",
        "resumable": True,
        "stem_paths": {
            "vocals": str(stems / "vocals.wav"),
            "instrumental": str(stems / "inst.wav"),
        },
        "params": {
            "audio_path": str(audio),
            "lyrics_path": str(lyrics),
            "bg_path": str(bg),
        },
    })

    job = _render(jid, audio, lyrics, bg, out_dir, render_instrumental=False, resume=True)

    assert job["status"] == "complete"
    assert "instrumental" not in calls
    assert "instrumental" not in job["files"]
    assert "separation" not in calls, "the stopped attempt's stems must be reused"


def test_process_endpoint_persists_the_instrumental_choice(monkeypatch, tmp_path):
    upload_dir, output_dir = tmp_path / "uploads", tmp_path / "outputs"
    upload_dir.mkdir()
    output_dir.mkdir()
    monkeypatch.setattr(app, "UPLOAD_DIR", upload_dir)
    monkeypatch.setattr(app, "OUTPUT_DIR", output_dir)
    monkeypatch.setattr(app, "_jobs", {})
    monkeypatch.setattr(app, "_persist_jobs", lambda: None)

    captured: dict = {}

    async def fake_run(job_id, **params):
        captured.update(params)

    monkeypatch.setattr(app, "_run_job", fake_run)

    res = TestClient(app.app).post(
        "/api/process",
        files={"audio": ("song.mp3", b"audio", "audio/mpeg")},
        data={
            "lyrics_text": "one\ntwo",
            "render_instrumental": "false",
            "stem_quality": "high",
        },
    )

    assert res.status_code == 200
    assert captured["render_instrumental"] is False
    assert captured["stem_quality"] == "high"
    stored = app._jobs[res.json()["job_id"]]["params"]
    assert stored["render_instrumental"] is False
    assert stored["stem_quality"] == "high"


def test_batch_endpoint_forwards_the_same_options(monkeypatch, tmp_path):
    upload_dir, output_dir = tmp_path / "uploads", tmp_path / "outputs"
    upload_dir.mkdir()
    output_dir.mkdir()
    monkeypatch.setattr(app, "UPLOAD_DIR", upload_dir)
    monkeypatch.setattr(app, "OUTPUT_DIR", output_dir)
    monkeypatch.setattr(app, "_jobs", {})
    monkeypatch.setattr(app, "_persist_jobs", lambda: None)

    captured: dict = {}

    async def fake_run(job_id, **params):
        captured.update(params)

    monkeypatch.setattr(app, "_run_job", fake_run)

    res = TestClient(app.app).post(
        "/api/process/batch",
        files=[
            ("audios", ("one.mp3", b"audio", "audio/mpeg")),
            ("lyrics_files", ("one.txt", b"one\ntwo", "text/plain")),
        ],
        data={"render_instrumental": "false", "stem_quality": "high"},
    )

    assert res.status_code == 200, res.text
    assert captured["render_instrumental"] is False
    assert captured["stem_quality"] == "high"


def test_process_endpoint_defaults_to_rendering_the_instrumental(monkeypatch, tmp_path):
    upload_dir, output_dir = tmp_path / "uploads", tmp_path / "outputs"
    upload_dir.mkdir()
    output_dir.mkdir()
    monkeypatch.setattr(app, "UPLOAD_DIR", upload_dir)
    monkeypatch.setattr(app, "OUTPUT_DIR", output_dir)
    monkeypatch.setattr(app, "_jobs", {})
    monkeypatch.setattr(app, "_persist_jobs", lambda: None)

    captured: dict = {}

    async def fake_run(job_id, **params):
        captured.update(params)

    monkeypatch.setattr(app, "_run_job", fake_run)

    res = TestClient(app.app).post(
        "/api/process",
        files={"audio": ("song.mp3", b"audio", "audio/mpeg")},
        data={"lyrics_text": "one\ntwo"},
    )

    assert res.status_code == 200
    assert captured["render_instrumental"] is True
    assert captured["stem_quality"] == "standard"
