"""Optional: separate and align a song on a free Colab GPU instead of this computer.

Needs Google's Colab CLI, signed in once by the user. On Windows the CLI lives
in WSL (it only supports Linux and macOS). Every failure raises
ColabUnavailable with a short reason, and the caller then does the work locally.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parent
WORKER = ROOT / "colab_worker.py"
_DEMUCS_MODELS = {"standard": "htdemucs", "high": "htdemucs_ft"}
# Engines that place the supplied lyrics on the vocals; the others stay local.
_REMOTE_ENGINES = {"combo": "combo", "auto": "combo", "forced": "forced"}
# One rented GPU at a time: free accounts are allowed very few sessions.
_LOCK = threading.Lock()

# Runs inside Linux. The trap releases the GPU however the script ends.
_RUN_SCRIPT = """#!/usr/bin/env bash
SESSION="$1"
cd "$(dirname "$0")" || exit 9
COLAB="$HOME/.local/bin/colab"
[ -x "$COLAB" ] || COLAB="$(command -v colab)"
[ -n "$COLAB" ] || { echo "LYRIC_ERROR: the Colab tool is not installed"; exit 10; }
trap '"$COLAB" stop -s "$SESSION" </dev/null >/dev/null 2>&1' EXIT
trap 'exit 130' INT TERM HUP
echo "LYRIC_STEP: Starting a Colab GPU"
"$COLAB" new -s "$SESSION" --gpu T4 </dev/null || exit 11
echo "LYRIC_STEP: Uploading the song to Colab"
"$COLAB" upload -s "$SESSION" job.zip /content/job.zip </dev/null || exit 12
echo "LYRIC_STEP: Separating and aligning on Colab"
"$COLAB" exec -s "$SESSION" -f colab_worker.py --timeout 600 </dev/null || exit 13
echo "LYRIC_STEP: Downloading the result from Colab"
"$COLAB" download -s "$SESSION" /content/result.zip result.zip </dev/null || exit 14
"""

_EXIT_REASONS = {
    10: "the Colab tool is not installed",
    11: "no Colab GPU could be started; check your sign-in and Colab limits",
    12: "the upload to Colab failed",
    13: "the work on Colab failed",
    14: "the result could not be downloaded",
    124: "Colab took too long",
}


class ColabUnavailable(RuntimeError):
    """Colab could not do this song; the message says why in a few words."""


def _timeout() -> int:
    try:
        return max(60, int(os.environ.get("LYRIC_COLAB_TIMEOUT", "900")))
    except ValueError:
        return 900


def _online() -> bool:
    try:
        with socket.create_connection(("colab.research.google.com", 443), timeout=5):
            return True
    except OSError:
        return False


def _linux_command(*args: str) -> list[str]:
    """A command that runs in Linux: directly, or through WSL on Windows."""
    if sys.platform != "win32":
        return list(args)
    if not shutil.which("wsl.exe"):
        raise ColabUnavailable("Windows Subsystem for Linux is not installed")
    distro = os.environ.get("LYRIC_COLAB_DISTRO", "Ubuntu")
    # --exec hands the arguments over as they are, without a shell re-reading them.
    return ["wsl.exe", "-d", distro, "--exec", *args]


def _linux_path(path: Path) -> str:
    text = str(Path(path).resolve())
    if sys.platform != "win32":
        return text
    drive, rest = os.path.splitdrive(text)
    if len(drive) != 2 or drive[1] != ":":
        raise ColabUnavailable("the project is not on a lettered drive")
    return f"/mnt/{drive[0].lower()}" + rest.replace("\\", "/")


def check_ready() -> dict:
    """{"ready", "message", "command"} for the upload form. Starts no GPU."""
    command = ""
    try:
        if not _online():
            raise ColabUnavailable("there is no internet connection")
        result = subprocess.run(
            _linux_command(
                "timeout", "40", "bash", "-c",
                'c="$HOME/.local/bin/colab"; [ -x "$c" ] || c="$(command -v colab)"; '
                '[ -n "$c" ] || exit 10; "$c" usage',
            ),
            stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
        )
        if result.returncode == 0:
            return {"ready": True, "message": "Colab is signed in and ready.", "command": ""}
        # Never shown or logged: the sign-in text carries a one-off code.
        output = (result.stdout + result.stderr).decode("utf-8", "replace").lower()
        if result.returncode == 10:
            raise ColabUnavailable("the Colab tool is not installed")
        if "authorization code" in output:
            command = " ".join(_linux_command("bash", "-lc", '"~/.local/bin/colab usage"'))
            raise ColabUnavailable("you are not signed in to Colab")
        raise ColabUnavailable("Colab did not answer")
    except (ColabUnavailable, OSError, subprocess.SubprocessError) as exc:
        reason = str(exc) if isinstance(exc, ColabUnavailable) else "Colab could not be checked"
        return {"ready": False, "message": f"This song would run on this computer: {reason}.",
                "command": command}


def _build_job(work: Path, audio: Path, lines: list[str], language: str,
               model: str, engine: Optional[str]) -> None:
    """Pack what the VM needs: the song, its lyric lines and the aligners code."""
    audio_name = "song" + audio.suffix.lower()
    job = {"audio": audio_name, "language": language, "model": model, "engine": engine}
    with zipfile.ZipFile(work / "job.zip", "w", zipfile.ZIP_STORED) as archive:
        archive.write(audio, audio_name)
        archive.writestr("lyrics.txt", "\n".join(lines))
        archive.writestr("job.json", json.dumps(job))
        for source in sorted((ROOT / "aligners").glob("*.py")):
            archive.write(source, f"aligners/{source.name}")
        archive.write(ROOT / "resources.py", "resources.py")
    shutil.copyfile(WORKER, work / "colab_worker.py")
    # Bytes, so Windows cannot turn the line endings into ones bash rejects.
    (work / "run.sh").write_bytes(_RUN_SCRIPT.replace("\r\n", "\n").encode("utf-8"))


def _stop_session(session: str) -> None:
    """Release the GPU when the script could not do it itself. Best effort."""
    try:
        subprocess.run(
            _linux_command(
                "bash", "-c",
                'c="$HOME/.local/bin/colab"; [ -x "$c" ] || c=colab; "$c" stop -s "$1"',
                "stop", session,
            ),
            stdin=subprocess.DEVNULL, capture_output=True, timeout=90,
        )
    except Exception as exc:
        print(f"[colab] Could not stop session {session}: {exc}")


def _log(line: str) -> None:
    """Print a line from the VM. It must never fail: its caller drains the pipe.

    Progress bars use characters a Windows console cannot encode, and an
    exception there would leave the run blocked with nobody reading it.
    """
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        print(f"[colab] {line}".encode(encoding, "replace").decode(encoding, "replace"))
    except (OSError, ValueError):
        pass


def _run_remote(work: Path, session: str, on_step: Callable[[str], None],
                cancelled: Callable[[], bool]) -> None:
    limit = _timeout()
    command = _linux_command(
        "timeout", "-k", "60", str(limit), "bash", _linux_path(work / "run.sh"), session,
    )
    process = subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    tail: list[str] = []

    def read() -> None:
        for raw in process.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            # The sign-in address carries a one-off code; keep it out of the log.
            if not line or "accounts.google.com" in line:
                continue
            tail.append(line)
            del tail[:-20]
            if line.startswith("LYRIC_STEP: "):
                on_step(line[len("LYRIC_STEP: "):])
            _log(line)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    deadline = time.monotonic() + limit + 120
    try:
        while process.poll() is None:
            if cancelled():
                raise InterruptedError("Job cancelled by user")
            if time.monotonic() > deadline:
                raise ColabUnavailable("Colab took too long")
            time.sleep(1)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=30)
            _stop_session(session)
    reader.join(timeout=10)
    if process.returncode != 0:
        _stop_session(session)
        reason = _EXIT_REASONS.get(process.returncode, "the Colab run failed")
        if any("authorization code" in line.lower() for line in tail):
            reason = "you are not signed in to Colab"
        raise ColabUnavailable(reason)


def _to_wav(source: Path, target: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(source), "-c:a", "pcm_s16le", str(target)],
        check=True, capture_output=True, timeout=600,
    )


def process_song(
    audio_path: str | Path,
    lyric_lines: list[str],
    out_dir: str | Path,
    *,
    language: str = "",
    quality: str = "standard",
    engine: str = "combo",
    on_step: Callable[[str], None] = lambda message: None,
    cancelled: Callable[[], bool] = lambda: False,
) -> dict:
    """Separate (and, for untimed lyrics, align) one song on Colab.

    `lyric_lines` is empty when the lyrics already carry their timings.
    Returns {"vocals", "instrumental", "alignment"}; "alignment" is None when
    the alignment is left to this computer.
    """
    audio = Path(audio_path)
    out_dir = Path(out_dir)
    if not _online():
        raise ColabUnavailable("there is no internet connection")

    while not _LOCK.acquire(timeout=1):
        if cancelled():
            raise InterruptedError("Job cancelled by user")
        on_step("Waiting for the Colab GPU")
    work = out_dir / "_colab"
    try:
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        remote_engine = _REMOTE_ENGINES.get(engine) if lyric_lines else None
        model = _DEMUCS_MODELS.get(quality, "htdemucs")
        _build_job(work, audio, lyric_lines, language, model, remote_engine)
        _run_remote(work, f"lyric-{uuid.uuid4().hex[:10]}", on_step, cancelled)

        try:
            with zipfile.ZipFile(work / "result.zip") as archive:
                wanted = ["vocals.flac", "instrumental.flac"]
                if remote_engine:
                    wanted.append("alignment.json")
                for name in wanted:
                    archive.extract(name, work)
            result = {"alignment": None}
            for kind in ("vocals", "instrumental"):
                target = out_dir / f"{audio.stem}_{kind}.wav"
                _to_wav(work / f"{kind}.flac", target)
                result[kind] = str(target)
            if remote_engine:
                target = out_dir / "_alignment.json"
                shutil.move(str(work / "alignment.json"), target)
                result["alignment"] = str(target)
        except (OSError, KeyError, zipfile.BadZipFile, subprocess.SubprocessError) as exc:
            raise ColabUnavailable("the result from Colab was incomplete") from exc
        return result
    except InterruptedError:  # a cancel, and also a kind of OSError
        raise
    except OSError as exc:
        raise ColabUnavailable(f"the song could not be prepared or sent ({exc})") from exc
    finally:
        shutil.rmtree(work, ignore_errors=True)
        _LOCK.release()
