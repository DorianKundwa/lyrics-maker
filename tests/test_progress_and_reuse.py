import shutil
import subprocess
import sys

import pytest

import colab_offload
import processor
import progress
import stem_separator

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


@needs_ffmpeg
def test_a_render_reports_how_far_it_has_got(tmp_path):
    seen = []
    with progress.listen(seen.append):
        processor._run_render(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=s=320x180", "-t", "2",
             str(tmp_path / "out.mp4")], "test")
    assert seen and 0.8 <= seen[-1] <= 1.0  # the last packet starts just short of the end
    assert seen == sorted(seen)


@needs_ffmpeg
def test_a_failing_render_still_raises_with_its_error(tmp_path):
    with progress.listen(lambda f: None), pytest.raises(subprocess.CalledProcessError) as failure:
        processor._run_render(["ffmpeg", "-t", "1", "-i", str(tmp_path / "missing"), "o.mp4"], "test")
    assert b"missing" in failure.value.stderr


def test_demucs_bars_add_up_across_passes():
    script = ("import sys\n"
              "for p in (0, 50, 100, 0, 50, 100):\n"
              "    sys.stderr.write('\\r%3d%%|####| ' % p)\n")
    seen = []
    with progress.listen(seen.append):
        result = progress.run_demucs([sys.executable, "-c", script], 2, 30, None)
    assert result.returncode == 0
    assert seen == [0.0, 0.25, 0.5, 0.5, 0.75, 1.0]


def test_the_same_song_is_not_separated_twice(tmp_path):
    song = tmp_path / "song.mp3"
    song.write_bytes(b"the audio")
    vocals, inst = tmp_path / "v.wav", tmp_path / "i.wav"
    vocals.write_bytes(b"vocals")
    inst.write_bytes(b"inst")
    out = str(tmp_path / "next_job")

    assert stem_separator.cached_stems(str(song), "standard", out) is None
    stem_separator.remember_stems(str(song), "standard", str(vocals), str(inst))
    found = stem_separator.cached_stems(str(song), "standard", out)
    assert [open(path, "rb").read() for path in found] == [b"vocals", b"inst"]
    assert stem_separator.cached_stems(str(song), "high", out) is None


def test_stem_cache_stays_under_its_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("LYRIC_STEM_CACHE_GB", "0")
    for name in ("a.mp3", "v.wav", "i.wav"):
        (tmp_path / name).write_bytes(name.encode())
    stem_separator.remember_stems(str(tmp_path / "a.mp3"), "standard",
                                  str(tmp_path / "v.wav"), str(tmp_path / "i.wav"))
    assert not list(stem_separator._STEM_CACHE.iterdir())


def test_signed_out_colab_is_reported_without_the_sign_in_link(monkeypatch):
    monkeypatch.setattr(colab_offload, "_online", lambda: True)
    monkeypatch.setattr(colab_offload, "_linux_command", lambda *args: list(args))
    monkeypatch.setattr(colab_offload.subprocess, "run", lambda cmd, **kwargs: subprocess.CompletedProcess(
        cmd, 1, b"Visit https://accounts.google.com/x?code=secret\nEnter the authorization code:", b""))
    status = colab_offload.check_ready()
    assert status["ready"] is False and "not signed in" in status["message"]
    assert "secret" not in str(status)


def test_the_job_shows_percentage_and_time_left(monkeypatch):
    import asyncio
    import time

    import app

    job = {"status": "running", "step_label": "Rendering lyrics video…"}
    monkeypatch.setitem(app._jobs, "j", job)

    def stage():
        report = progress.current()
        report(0.0)
        time.sleep(0.2)
        report(0.5)

    async def run():
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, app._with_progress, "j", loop, (65, 99), stage)

    asyncio.run(run())
    assert job["step"] == "Rendering lyrics video… 50% · under a minute left"
    assert job["progress"] == 82
