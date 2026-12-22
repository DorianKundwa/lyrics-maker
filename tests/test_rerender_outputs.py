"""Re-renders must ship corrected subtitles, and hung renders must time out."""
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402
import processor  # noqa: E402


def _fake_encode(monkeypatch):
    """Stand in for FFmpeg: touch the output path it was given."""
    def fake_run(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"mp4")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(processor.subprocess, "run", fake_run)


def test_rerender_rewrites_srt_and_lrc_with_the_corrected_timings(monkeypatch, tmp_path):
    _fake_encode(monkeypatch)
    bg = tmp_path / "bg.jpg"
    bg.write_bytes(b"img")
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"audio")
    out = tmp_path / "out"
    out.mkdir()

    segments = [
        {"start": 2.0, "end": 3.5, "text": "corrected line", "words": []},
        {"start": 4.25, "end": 5.0, "text": "second line", "words": []},
    ]

    processor.rerender_lyrics_video(
        str(bg), str(audio), segments, str(out / "lyrics_video_corrected.mp4"),
    )

    srt = (out / "lyrics.srt").read_text(encoding="utf-8")
    lrc = (out / "lyrics.lrc").read_text(encoding="utf-8")
    assert "00:00:02,000 --> 00:00:03,500" in srt
    assert "corrected line" in srt and "second line" in srt
    assert "[00:02.00]corrected line" in lrc
    assert "[00:04.25]second line" in lrc


def test_render_timeout_raises_a_readable_error(monkeypatch):
    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 60))

    monkeypatch.setattr(processor.subprocess, "run", fake_run)
    monkeypatch.setenv("LYRIC_RENDER_TIMEOUT", "60")

    with pytest.raises(processor.RenderTimeout) as excinfo:
        processor._run_render(["ffmpeg", "-i", "in", "out"], "Lyrics video render")

    message = str(excinfo.value)
    assert "Lyrics video render timed out" in message
    assert "LYRIC_RENDER_TIMEOUT" in message


def test_render_timeout_defaults_and_bounds(monkeypatch):
    import concurrency

    monkeypatch.delenv("LYRIC_RENDER_TIMEOUT", raising=False)
    assert concurrency.render_timeout() == 7200.0
    monkeypatch.setenv("LYRIC_RENDER_TIMEOUT", "900")
    assert concurrency.render_timeout() == 900.0
    monkeypatch.setenv("LYRIC_RENDER_TIMEOUT", "5")
    assert concurrency.render_timeout() == 60.0
    monkeypatch.setenv("LYRIC_RENDER_TIMEOUT", "not-a-number")
    assert concurrency.render_timeout() == 7200.0


def test_finished_rerender_records_are_pruned(monkeypatch, tmp_path):
    output = tmp_path / "corrected.mp4"
    output.write_bytes(b"mp4")
    now = time.time()
    monkeypatch.setattr(app, "_rerender_jobs", {
        "old": {"status": "complete", "output_path": str(output), "finished_at": now - app.RERENDER_RETENTION_SECONDS - 1},
        "fresh": {"status": "complete", "output_path": str(output), "finished_at": now},
        "gone": {"status": "complete", "output_path": str(tmp_path / "missing.mp4"), "finished_at": now},
        "busy": {"status": "running", "finished_at": now - 7200},
    })

    app._prune_rerender_jobs(now)

    assert set(app._rerender_jobs) == {"fresh", "busy"}
