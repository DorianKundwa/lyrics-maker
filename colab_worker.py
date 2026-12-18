"""Runs on the Colab VM, never on this computer: separate the vocals, align the lyrics.

colab_offload.py uploads job.zip (the song, its lyric lines and the aligners
package) and executes this file there. It leaves result.zip behind; the app
treats a missing result.zip as a failed run and processes the song locally.
"""
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

CONTENT = Path("/content")
WORK = CONTENT / "lyric_job"
RESULT = CONTENT / "result.zip"


def run(label, cmd, **kwargs):
    """Run a step, passing its output through so the connection stays active."""
    print(f"== {label}", flush=True)
    began = time.time()
    process = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        errors="replace", **kwargs,
    )
    tail = []
    for line in process.stdout:
        tail = (tail + [line.rstrip()])[-15:]
        print(line.rstrip(), flush=True)
    if process.wait() != 0:
        raise RuntimeError(f"{label} failed: " + " | ".join(tail[-3:]))
    print(f"== {label} took {time.time() - began:.0f}s", flush=True)


def cuda12_paths():
    """LD_LIBRARY_PATH with the pip-installed CUDA 12 libraries in front."""
    import sysconfig

    nvidia = Path(sysconfig.get_paths()["purelib"]) / "nvidia"
    found = [str(nvidia / name / "lib") for name in ("cublas", "cudnn")]
    return os.pathsep.join(found + [os.environ.get("LD_LIBRARY_PATH", "")]).rstrip(os.pathsep)


def main():
    RESULT.unlink(missing_ok=True)
    shutil.rmtree(WORK, ignore_errors=True)
    with zipfile.ZipFile(CONTENT / "job.zip") as archive:
        archive.extractall(WORK)
    job = json.loads((WORK / "job.json").read_text(encoding="utf-8"))

    packages = ["demucs", "torchcodec"]
    if job["engine"]:
        # The CUDA 12 libraries are what faster-whisper (the repair pass) loads;
        # Colab's own are newer.
        packages += ["faster-whisper", "pydub", "langdetect",
                     "nvidia-cublas-cu12", "nvidia-cudnn-cu12==9.*"]
    run("Installing packages", [sys.executable, "-m", "pip", "install", "-q", *packages])

    audio = WORK / job["audio"]
    extra = ["--shifts", "2", "--overlap", "0.5"] if job["model"] == "htdemucs_ft" else []
    run("Separating the vocals", [
        sys.executable, "-m", "demucs", "-n", job["model"], "--two-stems=vocals",
        "--float32", *extra, "-o", str(WORK / "separated"), str(audio),
    ])
    stems = WORK / "separated" / job["model"] / audio.stem

    outputs = []
    if job["engine"]:
        alignment = WORK / "alignment.json"
        code = (
            "import sys; from aligners import _run_engine; "
            "_run_engine(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5] or None)"
        )
        run("Aligning the lyrics", [
            sys.executable, "-c", code, job["engine"], str(stems / "vocals.wav"),
            str(WORK / "lyrics.txt"), str(alignment), job["language"] or "",
        ], cwd=str(WORK), env={
            **os.environ, "PYTHONUNBUFFERED": "1", "LD_LIBRARY_PATH": cuda12_paths(),
        })
        if not alignment.is_file():
            raise RuntimeError("Alignment produced no output")
        outputs.append(alignment)

    # FLAC keeps the download small; the app turns the stems back into WAV.
    for source, name in (("vocals.wav", "vocals.flac"), ("no_vocals.wav", "instrumental.flac")):
        target = WORK / name
        run(f"Compressing {name}", [
            "ffmpeg", "-y", "-loglevel", "error", "-i", str(stems / source),
            "-c:a", "flac", "-sample_fmt", "s16", str(target),
        ])
        outputs.append(target)

    partial = RESULT.with_suffix(".part")
    with zipfile.ZipFile(partial, "w", zipfile.ZIP_STORED) as archive:
        for path in outputs:
            archive.write(path, path.name)
    partial.replace(RESULT)
    print("LYRIC_JOB_OK", flush=True)


main()
