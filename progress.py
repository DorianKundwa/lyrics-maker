"""Report how far a long FFmpeg or Demucs command has got.

A worker thread registers a callback with `listen`; commands run on that thread
then stream their output and call it with a fraction from 0 to 1. With no
listener, callers use a plain subprocess.run as before.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from typing import Callable, Iterator, Optional

_local = threading.local()


@contextmanager
def listen(callback: Callable[[float], None]) -> Iterator[None]:
    previous = current()
    _local.callback = callback
    try:
        yield
    finally:
        _local.callback = previous


def current() -> Optional[Callable[[float], None]]:
    return getattr(_local, "callback", None)


def _lines(stream) -> Iterator[str]:
    """Lines ended by either newline or carriage return (tqdm redraws with \\r)."""
    pending = b""
    while chunk := stream.read1(4096):
        *lines, pending = re.split(rb"[\r\n]+", pending + chunk)
        yield from (line.decode("utf-8", "replace") for line in lines)
    if pending:
        yield pending.decode("utf-8", "replace")


def _run(cmd: list[str], watch: str, on_line: Callable[[str], None], timeout: float,
         env: Optional[dict] = None) -> subprocess.CompletedProcess:
    """Run `cmd`, feeding the `watch` stream ("stdout" or "stderr") to `on_line`."""
    other = "stderr" if watch == "stdout" else "stdout"
    # The stream nobody is reading goes to a file, so its pipe can never fill up.
    with tempfile.TemporaryFile() as spool:
        process = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL,
                                   **{watch: subprocess.PIPE, other: spool})
        expired = threading.Event()

        def stop() -> None:
            expired.set()
            process.kill()

        timer = threading.Timer(timeout, stop)
        timer.start()
        tail: list[str] = []
        try:
            for line in _lines(getattr(process, watch)):
                tail.append(line)
                del tail[:-20]
                on_line(line)
            process.wait()
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill()
                process.wait()
        if expired.is_set():
            raise subprocess.TimeoutExpired(cmd, timeout)
        spool.seek(0)
        streams = {watch: "\n".join(tail).encode("utf-8"), other: spool.read()}
    return subprocess.CompletedProcess(cmd, process.returncode, **streams)


def run_ffmpeg(cmd: list[str], duration: float, timeout: float) -> subprocess.CompletedProcess:
    report = current()

    def on_line(line: str) -> None:
        key, _, value = line.partition("=")
        if key == "out_time_us" and value.isdigit():
            report(min(1.0, int(value) / 1_000_000 / duration))

    return _run([cmd[0], "-progress", "pipe:1", "-nostats", *cmd[1:]], "stdout", on_line, timeout)


def run_demucs(cmd: list[str], passes: int, timeout: float, env: dict) -> subprocess.CompletedProcess:
    """`passes` is how many progress bars Demucs draws, one per model per shift."""
    report = current()
    state = {"bar": 0, "percent": 0}

    def on_line(line: str) -> None:
        match = re.search(r"(\d+)%\|", line)
        if not match:
            return
        percent = int(match.group(1))
        if percent < state["percent"]:
            state["bar"] += 1
        state["percent"] = percent
        report(min(1.0, (state["bar"] + percent / 100) / passes))

    return _run(cmd, "stderr", on_line, timeout, env)
