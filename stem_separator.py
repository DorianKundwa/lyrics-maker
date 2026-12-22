import hashlib
import os
import sys
import subprocess
import shutil
from pathlib import Path
from typing import Optional

import progress
import resources
from concurrency import render_timeout

# Permanent directory for Demucs / PyTorch model weights.
# Using a fixed path means the ~1.26 GB htdemucs model is downloaded
# ONCE and reused on every subsequent job, regardless of the job's
# output folder being deleted after processing.
_BASE_DIR   = Path(__file__).parent
_MODEL_CACHE = _BASE_DIR / ".model_cache"
_MODEL_CACHE.mkdir(exist_ok=True)

# Model per quality level. htdemucs_ft is the fine-tuned variant: it averages
# four sub-models, which gives cleaner vocals than htdemucs, at roughly 4-5x
# the runtime on a CPU-only machine.
_DEMUCS_MODELS = {"standard": "htdemucs", "high": "htdemucs_ft"}
# Test-time augmentation only for the slow path: two shifted predictions and a
# wider overlap window. Worth the extra passes when the user asked for accuracy.
_HIGH_QUALITY_ARGS = ["--shifts", "2", "--overlap", "0.5"]


def normalise_quality(quality: Optional[str]) -> str:
    """Map whatever the form (or an old job record) sends onto a known level."""
    value = str(quality or "").strip().lower()
    return "high" if value in ("high", "hq", "best", "accurate") else "standard"


def _channel_count(audio_path: str) -> int:
    """Channels in the first audio stream (2 when it cannot be probed)."""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=channels", "-of", "default=nw=1:nk=1",
                audio_path,
            ],
            capture_output=True, text=True, timeout=30,
        )
        return int((result.stdout or "").strip().splitlines()[0])
    except Exception:
        return 2


def _phase_cancel_filter(channels: int) -> str:
    """Subtract channels so centre-panned vocals cancel out.

    A mono source has no second channel to subtract (`c1`), which used to make
    FFmpeg fail and take the whole job down. Mono is duplicated into stereo
    instead; it cannot be phase-cancelled, but the render still succeeds.
    """
    if channels < 2:
        return "pan=stereo|c0=c0|c1=c0"
    return "pan=stereo|c0=c0-c1|c1=c0-c1"


def _demucs_exec() -> list[str]:
    """The demucs console script if installed, else the module in this venv."""
    found = shutil.which("demucs")
    return [found] if found else [sys.executable, "-m", "demucs"]


def _separate_with_demucs(
    audio_path: str,
    out_dir: str,
    base_name: str,
    model: str,
    extra_args: list[str],
    vocals_out: str,
    inst_out: str,
) -> tuple[str, str]:
    """Run one Demucs model and copy its two stems to the job's output names.

    Raises RuntimeError with the tail of Demucs's stderr when the run fails or
    produces no stem files, so the caller can report why it fell back.
    """
    print(f"Running Demucs ({model}) on {audio_path}...")
    # Point TORCH_HOME at our permanent cache so the model is
    # downloaded once and reused on all future jobs.
    env = os.environ.copy()
    env["TORCH_HOME"] = str(_MODEL_CACHE)
    env["OMP_NUM_THREADS"] = env["MKL_NUM_THREADS"] = str(resources.model_threads())

    # demucs outputs to out_dir / <model> / base_name / {vocals.wav, no_vocals.wav}
    cmd = _demucs_exec() + [
        "-n", model, "--two-stems=vocals", "--float32", *extra_args,
        "-o", out_dir, audio_path,
    ]
    timeout = render_timeout()
    try:
        if progress.current():
            # One bar per sub-model per shift: the fine-tuned model has four.
            passes = 4 * 2 if model.endswith("_ft") else 1
            result = progress.run_demucs(cmd, passes, timeout, env)
        else:
            result = subprocess.run(cmd, capture_output=True, env=env, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"timed out after {int(timeout // 60)} minutes") from exc
    if result.returncode != 0:
        lines = (result.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError(lines[-1] if lines else f"exit code {result.returncode}")

    model_dir = Path(out_dir) / model / base_name
    v_path = model_dir / "vocals.wav"
    i_path = model_dir / "no_vocals.wav"
    if not (v_path.exists() and i_path.exists()):
        raise RuntimeError("Demucs produced no stem files")

    shutil.copy(v_path, vocals_out)
    shutil.copy(i_path, inst_out)
    shutil.rmtree(Path(out_dir) / model, ignore_errors=True)
    return vocals_out, inst_out


# Separating a song is the slowest step, so its stems are kept for next time.
_STEM_CACHE = _BASE_DIR / ".stem_cache"


def _stem_cache_bytes() -> int:
    try:
        return int(float(os.environ.get("LYRIC_STEM_CACHE_GB", "3")) * 1024 ** 3)
    except ValueError:
        return 3 * 1024 ** 3


def _cache_entry(audio_path: str, quality: str) -> Path:
    digest = hashlib.sha256()
    with open(audio_path, "rb") as source:
        while block := source.read(1 << 20):
            digest.update(block)
    return _STEM_CACHE / f"{digest.hexdigest()[:32]}_{normalise_quality(quality)}"


def _link_or_copy(source: Path, target: Path) -> None:
    target.unlink(missing_ok=True)
    try:
        os.link(source, target)  # same disk: instant and takes no extra space
    except OSError:
        shutil.copy(source, target)


def cached_stems(audio_path: str, quality: str, out_dir: str) -> Optional[tuple[str, str]]:
    """(vocals, instrumental) in `out_dir` if this exact audio was separated before."""
    try:
        entry = _cache_entry(str(audio_path), quality)
        stored = (entry / "vocals.wav", entry / "instrumental.wav")
        if not all(path.is_file() for path in stored):
            return None
        os.makedirs(out_dir, exist_ok=True)
        base = Path(audio_path).stem
        vocals = Path(out_dir) / f"{base}_vocals.wav"
        instrumental = Path(out_dir) / f"{base}_instrumental.wav"
        _link_or_copy(stored[0], vocals)
        _link_or_copy(stored[1], instrumental)
        os.utime(entry)  # most recently used is evicted last
        return str(vocals), str(instrumental)
    except OSError as exc:
        print(f"Could not reuse separated stems: {exc}")
        return None


def remember_stems(audio_path: str, quality: str, vocals: str, instrumental: str) -> None:
    """Keep a good pair of stems, dropping the oldest once over the size limit."""
    try:
        entry = _cache_entry(str(audio_path), quality)
        entry.mkdir(parents=True, exist_ok=True)
        _link_or_copy(Path(vocals), entry / "vocals.wav")
        _link_or_copy(Path(instrumental), entry / "instrumental.wav")
        used = 0
        for old in sorted(_STEM_CACHE.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            used += sum(f.stat().st_size for f in old.iterdir())
            if used > _stem_cache_bytes():
                shutil.rmtree(old, ignore_errors=True)
    except OSError as exc:
        print(f"Could not keep the separated stems: {exc}")


def separate_audio(
    audio_path: str,
    engine: str,
    out_dir: str,
    warnings: Optional[list] = None,
    quality: str = "standard",
) -> tuple[str, str]:
    """
    Separates audio into vocals and instrumental tracks.
    Returns (vocals_path, instrumental_path).

    `quality` only applies to the Demucs engine: "standard" (default) or "high".
    If `warnings` is given, a message is appended to it whenever the separation
    falls back to a lower-quality path, so the caller can show it to the user.
    """
    def _warn(msg: str) -> None:
        print(msg)
        if warnings is not None:
            warnings.append(msg)

    audio_path = str(Path(audio_path).absolute())
    out_dir = str(Path(out_dir).absolute())
    os.makedirs(out_dir, exist_ok=True)
    
    base_name = Path(audio_path).stem
    vocals_out = os.path.join(out_dir, f"{base_name}_vocals.wav")
    inst_out = os.path.join(out_dir, f"{base_name}_instrumental.wav")
    
    if engine == "none":
        return audio_path, audio_path

    if engine == "demucs":
        level = normalise_quality(quality)
        try:
            return _separate_with_demucs(
                audio_path, out_dir, base_name, _DEMUCS_MODELS[level],
                _HIGH_QUALITY_ARGS if level == "high" else [],
                vocals_out, inst_out,
            )
        except Exception as e:
            if level != "high":
                _warn(f"Demucs failed ({e}); using FFmpeg phase cancellation instead.")
            else:
                # A missing htdemucs_ft download must not cost the user good
                # stems: retry with the model that is already cached.
                _warn(
                    f"High-accuracy vocal isolation ({_DEMUCS_MODELS['high']}) "
                    f"is unavailable ({e}); falling back to the standard Demucs model."
                )
                try:
                    return _separate_with_demucs(
                        audio_path, out_dir, base_name, _DEMUCS_MODELS["standard"],
                        [], vocals_out, inst_out,
                    )
                except Exception as inner:
                    _warn(
                        f"Standard Demucs also failed ({inner}); using FFmpeg "
                        "phase cancellation instead."
                    )

    _warn(
        "Vocal isolation is not available for this job: the vocals track is the full mix, "
        "so lyric timing may be less accurate."
    )

    # Fallback / FFmpeg engine
    print(f"Running FFmpeg phase cancellation on {audio_path}...")
    # Instrumental: subtract right from left to cancel center (vocals). Mono
    # input cannot be subtracted, so the filter is chosen from the source.
    inst_cmd = [
        "ffmpeg", "-y", "-i", audio_path,
        "-af", _phase_cancel_filter(_channel_count(audio_path)),
        inst_out
    ]
    timeout = render_timeout()
    try:
        subprocess.run(inst_cmd, check=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"FFmpeg phase cancellation timed out after {int(timeout // 60)} minutes."
        ) from exc
    
    # Vocals: Since simple phase cancellation can't perfectly isolate vocals, 
    # we'll just return the original audio as the "vocals" track for alignment purposes
    # (Alignment engines work fine with original audio, just better with isolated vocals)
    shutil.copy(audio_path, vocals_out)
    
    return vocals_out, inst_out
