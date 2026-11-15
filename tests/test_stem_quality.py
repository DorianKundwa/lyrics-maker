"""Demucs quality levels and the fallback chain that protects stem quality."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import stem_separator  # noqa: E402


def _fake_demucs(monkeypatch, calls, *, failing=()):
    """Record each separation command, writing stems unless the model fails."""
    def fake_run(cmd, capture_output=False, env=None, **kwargs):
        if "-n" not in cmd:
            calls.append(("ffmpeg", list(cmd)))
            Path(cmd[-1]).write_bytes(b"inst")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        model = cmd[cmd.index("-n") + 1]
        calls.append((model, list(cmd)))
        if model in failing:
            return subprocess.CompletedProcess(cmd, 1, b"", b"model download failed")

        out_dir = Path(cmd[cmd.index("-o") + 1])
        stem_dir = out_dir / model / Path(cmd[-1]).stem
        stem_dir.mkdir(parents=True, exist_ok=True)
        (stem_dir / "vocals.wav").write_bytes(b"vocals")
        (stem_dir / "no_vocals.wav").write_bytes(b"inst")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(stem_separator.subprocess, "run", fake_run)


def _audio(tmp_path):
    path = tmp_path / "song.wav"
    path.write_bytes(b"audio")
    return path


def test_high_quality_uses_the_fine_tuned_model_with_augmentation(monkeypatch, tmp_path):
    calls: list = []
    _fake_demucs(monkeypatch, calls)
    warnings: list = []

    vocals, instrumental = stem_separator.separate_audio(
        str(_audio(tmp_path)), "demucs", str(tmp_path / "out"), warnings, "high",
    )

    model, cmd = calls[0]
    assert model == "htdemucs_ft"
    assert ["--shifts", "2"] == cmd[cmd.index("--shifts"):cmd.index("--shifts") + 2]
    assert cmd[cmd.index("--overlap") + 1] == "0.5"
    assert "--float32" in cmd
    assert Path(vocals).exists() and Path(instrumental).exists()
    assert warnings == []


def test_standard_quality_skips_the_expensive_augmentation(monkeypatch, tmp_path):
    calls: list = []
    _fake_demucs(monkeypatch, calls)

    stem_separator.separate_audio(
        str(_audio(tmp_path)), "demucs", str(tmp_path / "out"),
    )

    model, cmd = calls[0]
    assert model == "htdemucs"
    assert "--shifts" not in cmd
    assert "--float32" in cmd, "the aligner must not read 16-bit clipped stems"


def test_unknown_quality_falls_back_to_standard(monkeypatch, tmp_path):
    calls: list = []
    _fake_demucs(monkeypatch, calls)

    stem_separator.separate_audio(
        str(_audio(tmp_path)), "demucs", str(tmp_path / "out"), None, "extreme",
    )

    assert calls[0][0] == "htdemucs"
    assert stem_separator.normalise_quality("EXTREME") == "standard"
    assert stem_separator.normalise_quality("high") == "high"


def test_failed_high_quality_retries_the_cached_model_not_ffmpeg(monkeypatch, tmp_path):
    calls: list = []
    _fake_demucs(monkeypatch, calls, failing={"htdemucs_ft"})
    warnings: list = []

    vocals, _instrumental = stem_separator.separate_audio(
        str(_audio(tmp_path)), "demucs", str(tmp_path / "out"), warnings, "high",
    )

    assert [model for model, _cmd in calls] == ["htdemucs_ft", "htdemucs"]
    assert Path(vocals).read_bytes() == b"vocals", "the standard model's stems must be used"
    assert any("High-accuracy" in w and "standard Demucs" in w for w in warnings)


def test_both_demucs_models_failing_reports_the_ffmpeg_fallback(monkeypatch, tmp_path):
    calls: list = []
    _fake_demucs(monkeypatch, calls, failing={"htdemucs", "htdemucs_ft"})
    warnings: list = []

    vocals, _instrumental = stem_separator.separate_audio(
        str(_audio(tmp_path)), "demucs", str(tmp_path / "out"), warnings, "high",
    )

    assert calls[-1][0] == "ffmpeg"
    assert Path(vocals).exists()
    assert any("FFmpeg phase cancellation" in w for w in warnings)
