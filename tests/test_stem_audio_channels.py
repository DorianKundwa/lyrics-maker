"""Mono sources must not break the FFmpeg phase-cancellation fallback."""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import stem_separator  # noqa: E402


def test_mono_duplicates_the_channel_instead_of_subtracting_one_that_is_missing():
    assert stem_separator._phase_cancel_filter(1) == "pan=stereo|c0=c0|c1=c0"


def test_stereo_keeps_the_phase_cancelling_filter():
    assert stem_separator._phase_cancel_filter(2) == "pan=stereo|c0=c0-c1|c1=c0-c1"


def _fake_ffmpeg(monkeypatch, calls):
    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        Path(cmd[-1]).write_bytes(b"wav")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(stem_separator.subprocess, "run", fake_run)


def test_ffmpeg_engine_uses_the_mono_filter_for_a_mono_source(monkeypatch, tmp_path):
    calls: list[list[str]] = []
    _fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(stem_separator, "_channel_count", lambda _path: 1)

    audio = tmp_path / "mono.wav"
    audio.write_bytes(b"audio")

    vocals, instrumental = stem_separator.separate_audio(
        str(audio), "ffmpeg", str(tmp_path / "out"),
    )

    filter_arg = calls[0][calls[0].index("-af") + 1]
    assert filter_arg == "pan=stereo|c0=c0|c1=c0"
    assert Path(vocals).exists() and Path(instrumental).exists()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_real_mono_file_is_separated_without_failing(tmp_path):
    audio = tmp_path / "mono.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
         "-ac", "1", "-ar", "44100", str(audio)],
        check=True, capture_output=True,
    )

    assert stem_separator._channel_count(str(audio)) == 1

    _vocals, instrumental = stem_separator.separate_audio(
        str(audio), "ffmpeg", str(tmp_path / "out"),
    )

    assert Path(instrumental).stat().st_size > 0
