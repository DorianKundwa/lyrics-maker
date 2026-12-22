"""
Lyrics Video Maker — FastAPI Backend
"""

import asyncio
import json
import math
import os
import shutil
import uuid
import re
import threading
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from starlette.background import BackgroundTask

import progress
import resources
from concurrency import run_stem
from fastapi import BackgroundTasks, FastAPI, File, Form, UploadFile, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import processor as proc
import repost_export
import lyrics_fetcher as lf
import youtube_downloader as yt
from previews import (
    _prewarm_previews, _prune_style_previews, _safe_preview_colour,
    _safe_preview_font, router as preview_router,
)
from dotenv import load_dotenv

# ─── Setup ───────────────────────────────────────────────────────────────────

BASE_DIR   = Path(__file__).parent
load_dotenv(BASE_DIR / ".env")
UPLOAD_DIR = BASE_DIR / "uploads"
OUTPUT_DIR = BASE_DIR / "outputs"
STATIC_DIR = BASE_DIR / "static"
YT_DIR     = BASE_DIR / "youtube_downloads"

for d in (UPLOAD_DIR, OUTPUT_DIR, STATIC_DIR):
    d.mkdir(exist_ok=True)

@asynccontextmanager
async def _lifespan(_app):
    """Kick off the best-effort preview prewarm and cancel it on shutdown."""
    task = asyncio.create_task(_prewarm_previews(_jobs))
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass


app = FastAPI(title="Lyrics Video Maker", version="1.0.0", lifespan=_lifespan)


app.include_router(preview_router)

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _allowed_host(header: str) -> bool:
    """True for loopback names and anything listed in LYRIC_ALLOWED_HOSTS."""
    try:
        name = (urlparse(f"//{header}").hostname or "").lower()
    except ValueError:
        return False
    extra = {
        item.strip().lower()
        for item in os.getenv("LYRIC_ALLOWED_HOSTS", "").split(",")
        if item.strip()
    }
    return name in _LOCAL_HOSTS or name.endswith(".localhost") or name in extra


@app.middleware("http")
async def _reject_cross_site_writes(request: Request, call_next):
    """Block cross-site browser writes (CSRF).

    The server has no login by design, so without this any web page open in the
    browser could POST a multipart form here and queue renders. Requests with no
    Origin header (curl, scripts, the test client) are unaffected.

    The Host header is checked too: with DNS rebinding a hostile page reaches
    this server under its own name, where Origin and Host agree.
    """
    if not _allowed_host(request.headers.get("host", "")):
        return JSONResponse(
            {"error": "Unknown host. Add it to LYRIC_ALLOWED_HOSTS to allow it."},
            status_code=403,
        )
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin and urlparse(origin).netloc != request.headers.get("host", ""):
            return JSONResponse(
                {"error": "Cross-origin request blocked."}, status_code=403
            )
    return await call_next(request)


# In-memory job store  {job_id: {...}}
_jobs: dict[str, dict] = {}

# ─── Alignment / Editor ──────────────────────────────────────────────────────

ALIGN_DIR  = Path(__file__).parent / "alignments"
ALIGN_DIR.mkdir(exist_ok=True)
JOBS_STORE = ALIGN_DIR / "_jobs_store.json"

# Editor audio/background copies and engine JSONs are kept this long so old
# jobs can be re-rendered; after that they are pruned on the next submission.
ALIGNMENT_RETENTION_SECONDS = 7 * 24 * 60 * 60
# Rendered videos stay downloadable this long, then go on the next submission.
# shortcut: age only, no size cap; add one if outputs/ fills the disk.
OUTPUT_RETENTION_SECONDS = 7 * 24 * 60 * 60
# Upload folders of finished jobs; the editor keeps its own copies in ALIGN_DIR.
UPLOAD_RETENTION_SECONDS = 60 * 60
# Inputs for failed/interrupted jobs are kept this long so they can be resumed.
RESUMABLE_RETENTION_SECONDS = 7 * 24 * 60 * 60
# Finished entries stay in the history panel and the persisted store this long.
JOB_RECORD_RETENTION_SECONDS = 30 * 24 * 60 * 60
# Re-render status records are tiny but were never dropped, so the dict grew for
# the life of the process. Finished records last as long as their video, which
# their download routes need.
RERENDER_RETENTION_SECONDS = OUTPUT_RETENTION_SECONDS

_rerender_jobs: dict[str, dict] = {}


_RERENDER_STORE_NAME = "_rerender_store.json"


def _persist_rerender_jobs() -> None:
    """Save re-render records so their downloads survive a restart."""
    try:
        with _persist_lock:
            path = ALIGN_DIR / _RERENDER_STORE_NAME
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(_rerender_jobs, default=str), encoding="utf-8")
            tmp.replace(path)
    except Exception:
        import traceback
        traceback.print_exc()


def _load_rerender_store() -> None:
    try:
        stored = json.loads((ALIGN_DIR / _RERENDER_STORE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(stored, dict):
        return
    for rerender_id, record in stored.items():
        if not isinstance(record, dict):
            continue
        if record.get("status") in ("queued", "running"):
            record.update(
                status="error", step="Interrupted",
                error="Lyrics Video Maker stopped during this render. Start it again.",
                finished_at=time.time(),
            )
        _rerender_jobs.setdefault(rerender_id, record)


def _job_input_paths(job: dict) -> dict[str, Path]:
    params = job.get("params") or {}
    paths: dict[str, Path] = {}
    for key in ("audio_path", "lyrics_path", "bg_path"):
        value = params.get(key)
        if value:
            paths[key] = Path(value)
    outro = params.get("outro_path")
    if outro:
        paths["outro_path"] = Path(outro)
    return paths


def _missing_job_inputs(job: dict) -> list[str]:
    return [str(path) for path in _job_input_paths(job).values() if not path.exists()]


def _can_resume(job: dict) -> bool:
    return bool(job.get("params")) and not _missing_job_inputs(job)


# Worker threads and the event loop both save; they share one temp file.
_persist_lock = threading.RLock()


def _persist_jobs() -> None:
    """Atomically write every job record, including failed/resumable ones."""
    try:
        with _persist_lock:
            tmp = JOBS_STORE.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(_jobs, indent=2, default=str))
            tmp.replace(JOBS_STORE)
    except Exception:
        import traceback
        traceback.print_exc()


def _load_jobs_store() -> None:
    """Restore jobs and mark unfinished work as interrupted after a restart.

    A queued/running record cannot still be running in a fresh process, so it is
    surfaced as a resumable error instead of staying stuck at its last stage.
    """
    if not JOBS_STORE.exists():
        return
    try:
        stored = json.loads(JOBS_STORE.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(stored, dict):
        return
    now = time.time()
    changed = False
    for jid, data in stored.items():
        if jid in _jobs or not isinstance(data, dict):
            continue
        if data.get("status") in ("queued", "running"):
            resumable = _can_resume(data)
            data.update(
                status="error",
                step="Interrupted",
                error=(
                    "Lyrics Video Maker stopped before this job finished. Resume it to continue."
                    if resumable
                    else "Lyrics Video Maker stopped before this job finished, and its input files are no longer available."
                ),
                error_code="interrupted",
                finished_at=now,
                last_update_at=now,
                resumable=resumable,
            )
            changed = True
        elif "resumable" not in data:
            # Keep legacy completed records readable without rewriting the store
            # just because this field was added later.
            data["resumable"] = False
        # Backfill top-level title/artist from params for records that pre-date
        # the top-level field (they only stored it inside params).
        if "title" not in data and isinstance(data.get("params"), dict):
            data["title"] = data["params"].get("title", "")
        if "artist" not in data and isinstance(data.get("params"), dict):
            data["artist"] = data["params"].get("artist", "")
        _jobs[jid] = data
    if changed:
        _persist_jobs()


_load_jobs_store()
_load_rerender_store()


def _save_jobs_store() -> None:
    """Compatibility wrapper for older call sites."""
    _persist_jobs()


def _srt_time(ts: str) -> float:
    """Parse SRT timestamp 'HH:MM:SS,mmm' to seconds."""
    h, m, rest = ts.split(":")
    s, ms = rest.split(",")
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000


def _parse_srt(srt_path: Path) -> list:
    """Parse an SRT file into a list of Lyric Editor segment dicts."""
    text = srt_path.read_text(encoding="utf-8", errors="replace")
    segments = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [ln.strip() for ln in block.strip().splitlines() if ln.strip()]
        if len(lines) < 3:
            continue
        m = re.match(r"(\d+:\d+:\d+,\d+)\s*-->\s*(\d+:\d+:\d+,\d+)", lines[1])
        if not m:
            continue
        segments.append({
            "index":    len(segments),
            "start":    round(_srt_time(m.group(1)), 3),
            "end":      round(_srt_time(m.group(2)), 3),
            "text":     " ".join(lines[2:]),
            "y_offset": 0,
            "words":    [],
        })
    return segments


def _mark_doubtful(segment: dict, item: dict) -> None:
    """Flag a line the aligner was unsure of.

    Stored as the flagged timing itself, so the editor drops the mark as soon as
    the line is moved.
    """
    if item.get("doubtful"):
        segment["doubtful"] = [segment["start"], segment["end"]]


def _segments_from_timed(timed: Optional[list]) -> list:
    """Convert the renderer's timed segments into Lyric Editor segments.

    Keeping the word arrays is what lets the editor re-render with the original
    karaoke highlighting instead of falling back to plain per-line text.
    """
    segments = []
    for index, item in enumerate(timed or []):
        try:
            start = float(item["start"])
            end = float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue
        segment = {
            "index":      index,
            "start":      round(start, 3),
            "end":        round(end, 3),
            "text":       str(item.get("text", "")),
            "y_offset":   0,
            "words":      item.get("words") or [],
            "orig_start": round(start, 3),
            "orig_end":   round(end, 3),
        }
        if item.get("outro"):
            segment["outro"] = True
        _mark_doubtful(segment, item)
        segments.append(segment)
    return segments


def _save_alignment_for_editor(
    job_id: str,
    audio_path,
    bg_path,
    out_dir: Path,
    title: str,
    artist: str,
    font_name: str,
    font_size: int,
    word_highlight: bool,
    language: str = "en",
    active_color: str = "#FFFFFF",
    upcoming_color: str = "#FF0000",
    sung_color: str = "#FFFFFF",
    lyric_style: str = "classic",
    style_options: Optional[dict] = None,
    timed: Optional[list] = None,
    vocals_path=None,
) -> None:
    """
    Called after a successful render (before cleanup).
    • Parses the SRT written by the processor into editor segments.
    • Copies source audio + background to ALIGN_DIR/<job_id>/ for re-renders.
    • Saves <job_id>_alignment.json consumed by the Lyric Editor.
    """
    segments = _segments_from_timed(timed)
    if not segments:
        # Older jobs (and any render that could not return its timings) still
        # fall back to the line-level SRT.
        srt_path = out_dir / "lyrics.srt"
        if not srt_path.exists():
            return
        segments = _parse_srt(srt_path)
    total_duration = 0.0
    lv             = out_dir / "lyrics_video.mp4"
    if lv.exists():
        try:
            total_duration = proc.get_media_duration(str(lv))
        except Exception as exc:
            print(f"Could not read lyrics video duration for the editor: {exc}")

    # Persist source files for future re-renders
    align_job_dir = ALIGN_DIR / job_id
    align_job_dir.mkdir(exist_ok=True)

    # Prefer already-concatenated audio (includes outro) if available
    combined = out_dir / "_combined.m4a"
    if combined.exists():
        audio_dest = align_job_dir / "audio_combined.m4a"
        shutil.copy2(str(combined), str(audio_dest))
    else:
        audio_dest = align_job_dir / f"audio{Path(str(audio_path)).suffix}"
        shutil.copy2(str(audio_path), str(audio_dest))

    bg_dest = align_job_dir / f"bg{Path(str(bg_path)).suffix}"
    shutil.copy2(str(bg_path), str(bg_dest))

    vocals_dest = None
    if vocals_path and Path(vocals_path) != Path(audio_path) and Path(vocals_path).exists():
        # 16 kHz mono FLAC is what the aligners listen to, at about 1 MB a minute.
        candidate = align_job_dir / "vocals.flac"
        try:
            proc._run_render(
                ["ffmpeg", "-y", "-i", str(vocals_path), "-ac", "1", "-ar", "16000", str(candidate)],
                "Vocal stem copy",
            )
            vocals_dest = candidate
        except Exception as exc:
            print(f"Could not keep the vocal stem for re-alignment: {exc}")

    alignment = {
        "job_id":         job_id,
        "segments":       segments,
        "total_duration": total_duration,
        "font_name":      font_name,
        "font_size":      font_size,
        "word_highlight": word_highlight,
        "language":       language,
        "active_color":   active_color,
        "upcoming_color": upcoming_color,
        "sung_color":     sung_color,
        "lyric_style":    lyric_style,
        "style_options":  style_options or {},
        "audio_path":     str(audio_dest),
        "vocals_path":    str(vocals_dest) if vocals_dest else "",
        "bg_path":        str(bg_dest),
        "out_dir":        str(out_dir),
        "title":          title,
        "artist":         artist,
    }

    align_path = ALIGN_DIR / f"{job_id}_alignment.json"
    align_path.write_text(json.dumps(alignment, indent=2), encoding="utf-8")
    _jobs[job_id]["alignment_path"] = str(align_path)


# ─── Static / Index ──────────────────────────────────────────────────────────

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/editor")
def editor():
    return FileResponse(STATIC_DIR / "editor.html")


@app.get("/api/style_specs")
def style_specs():
    """Style catalogue + fine-tune options; the picker builds both from this."""
    return JSONResponse(
        proc.style_specs_payload(),
        headers={"Cache-Control": "private, max-age=300"},
    )


# ─── Upload & Process ────────────────────────────────────────────────────────

def _copy_upload(upload: UploadFile, dest: Path) -> None:
    """Copy an upload's spooled body to `dest`, enforcing the size cap."""
    max_size = 500 * 1024 * 1024 # 500 MB
    written = 0
    source = upload.file
    try:
        source.seek(0)
    except Exception:
        pass
    with open(dest, "wb") as f:
        while chunk := source.read(1024 * 1024):
            written += len(chunk)
            if written > max_size:
                raise ValueError("File exceeds maximum allowed size (500MB).")
            f.write(chunk)


async def _save(upload: UploadFile, dest: Path) -> Path:
    """Save one upload without blocking the event loop.

    Starlette has already spooled the multipart body, so this is plain file IO.
    A 500 MB upload used to stall polling and every other job while it was
    written on the loop.
    """
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _copy_upload, upload, dest)
    return dest


# How many songs may render at the same time. Each song holds one slot for its
# whole pipeline, so this is also the batch's real parallelism.
DEFAULT_JOB_SLOTS = 3
MIN_JOB_SLOTS = 1
MAX_JOB_SLOTS = 4

# The panel can change the slot count while the server runs; the choice is saved
# here so a restart keeps it. LYRIC_JOB_CONCURRENCY stays the default, and other
# modules (FFmpeg's thread budget) read the same variable.
SETTINGS_STORE = ALIGN_DIR / "_settings.json"


_MEMORY_RETRY_SECONDS = 5


def _job_concurrency() -> int:
    """Job slots from LYRIC_JOB_CONCURRENCY (default 3), clamped to 1-4."""
    try:
        raw = os.environ.get("LYRIC_JOB_CONCURRENCY", str(DEFAULT_JOB_SLOTS))
        return max(MIN_JOB_SLOTS, min(MAX_JOB_SLOTS, int(raw)))
    except ValueError:
        return DEFAULT_JOB_SLOTS


def _load_settings() -> None:
    """Apply the slot count saved from the panel, if there is one."""
    try:
        data = json.loads(SETTINGS_STORE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    slots = data.get("job_slots") if isinstance(data, dict) else None
    if isinstance(slots, int) and MIN_JOB_SLOTS <= slots <= MAX_JOB_SLOTS:
        os.environ["LYRIC_JOB_CONCURRENCY"] = str(slots)


def _save_settings(slots: int) -> None:
    try:
        tmp = SETTINGS_STORE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"job_slots": slots}, indent=2), encoding="utf-8")
        tmp.replace(SETTINGS_STORE)
    except OSError:
        import traceback
        traceback.print_exc()


_load_settings()


class _SlotGate:
    """Resizable limit on how many songs render at once.

    asyncio.Semaphore cannot change capacity, and the panel can change the slot
    count while songs are already rendering: raising it wakes queued songs at
    once, lowering it lets the running ones finish and admits new work only
    below the new count. Each running song also gets a slot number (1, 2, 3…)
    so the concurrent-jobs board can name the row it occupies.
    """

    def __init__(self) -> None:
        self._cond = asyncio.Condition()
        self.active = 0
        self._used: set[int] = set()

    async def acquire(self) -> int:
        while True:
            async with self._cond:
                while self.active >= _job_concurrency():
                    await self._cond.wait()
                # A first song always starts; more only while there is free RAM.
                if not self.active or resources.room_for_another_song():
                    slot = 1
                    while slot in self._used:
                        slot += 1
                    self._used.add(slot)
                    self.active += 1
                    return slot
            # Nothing notifies when memory frees up, so look again shortly.
            await asyncio.sleep(_MEMORY_RETRY_SECONDS)

    async def release(self, slot: int) -> None:
        async with self._cond:
            self._used.discard(slot)
            self.active = max(0, self.active - 1)
            self._cond.notify_all()

    async def capacity_changed(self) -> None:
        """Wake waiting songs after the limit grew (or shrank)."""
        async with self._cond:
            self._cond.notify_all()


_gate: Optional[_SlotGate] = None
_gate_loop: Optional[asyncio.AbstractEventLoop] = None


def _get_gate() -> _SlotGate:
    # Built inside the running loop: a Condition created at import can bind to
    # the wrong loop. A different loop (tests) starts a fresh gate.
    global _gate, _gate_loop
    loop = asyncio.get_running_loop()
    if _gate is None or _gate_loop is not loop:
        _gate = _SlotGate()
        _gate_loop = loop
    return _gate


# Strong references to the running job tasks, so they are not garbage
# collected while the semaphore still has them queued.
_job_tasks: set[asyncio.Task] = set()


def _schedule_job(job_id: str, **params) -> None:
    """Run a queued job as its own task, letting the slot gate schedule it.

    Starlette awaits BackgroundTasks one after another, so a batch queued that
    way would run song by song and never use the second job slot.
    """
    task = asyncio.create_task(_run_job(job_id, **params))
    _job_tasks.add(task)
    task.add_done_callback(_job_tasks.discard)


def _existing_outputs(job: dict) -> list[str]:
    """Which rendered files of a finished job still exist on disk."""
    files = job.get("files") or {}
    if not isinstance(files, dict):
        return []
    return [
        key for key in ("lyrics_video", "instrumental", "thumbnail")
        if files.get(key) and Path(str(files[key])).exists()
    ]


def _job_timestamp(job: dict) -> float:
    """Most recent known timestamp for a job record, 0 when it has none."""
    for key in ("finished_at", "last_update_at", "queued_at"):
        value = job.get(key)
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return 0.0


def _prune_job_records(now: float) -> bool:
    """Forget finished jobs past the retention window.

    Output folders are deleted after a while, but every record used to stay in
    memory and in alignments/_jobs_store.json forever, so both grew with each
    song ever rendered.
    """
    stale: list[str] = []
    for jid, job in _jobs.items():
        if job.get("status") in ("queued", "running") or job.get("resumable"):
            continue
        # A finished job whose outputs are all gone has nothing left to download
        # or edit, so keeping its record only fills the history with dead cards.
        if job.get("status") == "complete" and not _existing_outputs(job):
            stale.append(jid)
            continue
        stamped = _job_timestamp(job)
        # A record with no usable timestamp at all is kept: better a stale entry
        # in the history panel than deleting a job whose times could not be read.
        if stamped > 0 and now - stamped > JOB_RECORD_RETENTION_SECONDS:
            stale.append(jid)
    for jid in stale:
        _jobs.pop(jid, None)
    return bool(stale)


def _prune_rerender_jobs(now: float) -> None:
    """Drop finished re-render records, and any whose video has disappeared."""
    for rerender_id, job in list(_rerender_jobs.items()):
        if job.get("status") in ("queued", "running"):
            continue
        path = job.get("output_path")
        if path and not Path(path).exists():
            _rerender_jobs.pop(rerender_id, None)
            continue
        finished = job.get("finished_at") or 0
        if finished and now - finished > RERENDER_RETENTION_SECONDS:
            _rerender_jobs.pop(rerender_id, None)


def _cleanup_old_outputs():
    now = time.time()
    changed = False
    for base_dir, keep in ((OUTPUT_DIR, OUTPUT_RETENTION_SECONDS),
                           (UPLOAD_DIR, UPLOAD_RETENTION_SECONDS)):
        if not base_dir.exists():
            continue
        for d in base_dir.iterdir():
            if not d.is_dir():
                continue
            job = _jobs.get(d.name, {})
            # Never delete files of a job that is still waiting or running.
            if job.get("status") in ("queued", "running"):
                continue
            if job.get("resumable"):
                finished = (
                    job.get("finished_at")
                    or job.get("last_update_at")
                    or job.get("queued_at")
                    or now
                )
                if now - finished <= RESUMABLE_RETENTION_SECONDS:
                    continue
                job["resumable"] = False
                changed = True
            if now - d.stat().st_mtime <= keep:
                continue
            shutil.rmtree(d, ignore_errors=True)
    changed = _prune_job_records(now) or changed
    _prune_rerender_jobs(now)
    _prune_style_previews(now)
    if changed:
        _persist_jobs()


def _cleanup_old_alignments() -> None:
    """Prune editor assets and engine JSONs older than the retention window.

    Every completed job keeps a copy of its audio and background for later
    re-renders. Without this the folder grows by several MB per song forever.
    """
    now = time.time()
    try:
        entries = list(ALIGN_DIR.iterdir())
    except OSError:
        entries = []
    keep = {JOBS_STORE.name, SETTINGS_STORE.name, _RERENDER_STORE_NAME}
    aged: list[tuple[str, Path]] = []
    newest: dict[str, float] = {}
    # A job's files live or die together: an old original must not be removed
    # while a newer corrected copy still needs it.
    for entry in entries:
        if entry.name in keep:
            continue
        job_id = entry.name.split("_alignment", 1)[0] if entry.is_file() else entry.name
        try:
            newest[job_id] = max(newest.get(job_id, 0.0), entry.stat().st_mtime)
        except OSError:
            continue
        aged.append((job_id, entry))
    for job_id, entry in aged:
        if _jobs.get(job_id, {}).get("status") in ("queued", "running"):
            continue
        if now - newest[job_id] <= ALIGNMENT_RETENTION_SECONDS:
            continue
        try:
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink()
        except OSError:
            pass

    # Engine output is an intermediate cache; nothing reads it after the render.
    engine_dir = BASE_DIR / "aligners" / "alignments"
    if not engine_dir.exists():
        return
    for entry in engine_dir.glob("*.json"):
        try:
            if now - entry.stat().st_mtime > ALIGNMENT_RETENTION_SECONDS:
                entry.unlink()
        except OSError:
            pass


def _new_job_id(artist: str, title: str) -> str:
    """Unique per submission, so two jobs for the same song never share folders."""
    suffix = uuid.uuid4().hex[:8]
    # "AC/DC" is a name, not a path. Short parts keep Windows paths usable.
    artist, title = (re.sub(r"[\\/]", "_", value or "") for value in (artist, title))
    if artist and title:
        return f"{_safe(artist, 'artist', 40)}_{_safe(title, 'song', 40)}_{suffix}"
    if artist or title:
        return f"{_safe(artist or title, 'job', 60)}_{suffix}"
    return str(uuid.uuid4())


async def _store_job(
    *,
    audio: UploadFile,
    background: Optional[UploadFile],
    lyrics: Optional[UploadFile],
    lyrics_text: Optional[str],
    outro: Optional[UploadFile],
    outro_text: str,
    title: str,
    artist: str,
    font_name: str,
    font_size: int,
    bg_color: str,
    stem_engine: str,
    word_highlight: bool,
    language: str,
    active_color: str,
    upcoming_color: str,
    sung_color: str,
    lyric_style: str,
    style_options: Optional[dict] = None,
    render_instrumental: bool = True,
    stem_quality: str = "standard",
    use_colab: bool = False,
) -> tuple[str, dict]:
    """Save one song's uploads and record its queued job.

    Returns ``(job_id, params)``. Raises ValueError (bad or oversized upload) or
    OSError (disk) after removing both the upload and output folders, so a
    rejected submission leaves no half-made job behind.
    """
    job_id = _new_job_id(artist, title)
    job_dir = UPLOAD_DIR / job_id
    out_dir = OUTPUT_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    taken: set[str] = set()

    def unique(filename: Optional[str], fallback: str) -> Path:
        # An outro named like the song used to overwrite it.
        name = _safe(filename, fallback)
        candidate, number = name, 1
        while candidate.lower() in taken:
            number += 1
            candidate = f"{number}_{name}"
        taken.add(candidate.lower())
        return job_dir / candidate

    try:
        # Save uploads
        audio_path  = await _save(audio, unique(audio.filename, "audio"))
        if background and background.filename:
            bg_path = await _save(background, unique(background.filename, "background.jpg"))
        else:
            # Create solid color background
            bg_path = unique("background.jpg", "background.jpg")
            from PIL import Image
            img = Image.new("RGB", (1920, 1080), bg_color)
            img.save(bg_path, "JPEG")

        outro_path  = None
        if outro and outro.filename:
            outro_path = await _save(outro, unique(outro.filename, "outro"))

        if lyrics and lyrics.filename:
            lyrics_path = await _save(lyrics, unique(lyrics.filename, "lyrics.txt"))
        elif lyrics_text and lyrics_text.strip():
            lyrics_path = unique("lyrics.txt", "lyrics.txt")
            with open(lyrics_path, "w", encoding="utf-8") as f:
                f.write(lyrics_text)
        else:
            raise ValueError("Lyrics file or text must be provided.")

    except (ValueError, OSError):
        shutil.rmtree(job_dir, ignore_errors=True)
        shutil.rmtree(out_dir, ignore_errors=True)
        raise

    now = time.time()
    params = {
        "audio_path": str(audio_path),
        "lyrics_path": str(lyrics_path),
        "bg_path": str(bg_path),
        "outro_path": str(outro_path) if outro_path else None,
        "out_dir": str(out_dir),
        "title": title,
        "artist": artist,
        "font_name": _safe_preview_font(font_name),
        "font_size": max(10, min(150, int(font_size))),
        "stem_engine": stem_engine,
        "stem_quality": stem_quality,
        "use_colab": bool(use_colab),
        "render_instrumental": bool(render_instrumental),
        "word_highlight": word_highlight,
        "language": language,
        "active_color": _safe_preview_colour(active_color, "#FFFFFF"),
        "upcoming_color": _safe_preview_colour(upcoming_color, "#FF0000"),
        "sung_color": _safe_preview_colour(sung_color, "#FFFFFF"),
        "lyric_style": lyric_style,
        "style_options": style_options or {},
        "outro_text": outro_text or "Thanks for watching!",
    }
    _jobs[job_id] = {
        "status": "queued",
        "step": "Queued…",
        "progress": 0,
        "error": None,
        "title": title,
        "artist": artist,
        "created_at": now,
        "queued_at": now,
        "last_update_at": now,
        "attempts": 1,
        "resumable": False,
        "params": params,
    }
    _persist_jobs()
    return job_id, params


def _batch_stem(name: str) -> str:
    """Filename stem used to pair a batch's audio with its lyrics."""
    return Path(name or "").stem.strip().lower()


def pair_batch_files(
    audios: list[UploadFile], lyrics_files: list[UploadFile]
) -> tuple[list[tuple[UploadFile, UploadFile]], list[str]]:
    """Pair each audio upload with the lyrics file that shares its filename stem.

    Returns ``(pairs, problems)``. Matching is case-insensitive: ``Song.mp3``
    pairs with ``song.txt``. Any problem means the whole batch must be rejected
    before a job is queued, so a song never silently renders another song's
    lyrics.
    """
    by_stem: dict[str, list[UploadFile]] = {}
    for lyrics in lyrics_files or []:
        if lyrics and lyrics.filename:
            by_stem.setdefault(_batch_stem(lyrics.filename), []).append(lyrics)

    pairs: list[tuple[UploadFile, UploadFile]] = []
    problems: list[str] = []
    audio_stems: dict[str, list[str]] = {}
    for audio in audios or []:
        if not audio or not audio.filename:
            continue
        stem = _batch_stem(audio.filename)
        audio_stems.setdefault(stem, []).append(audio.filename)
        matches = by_stem.get(stem, [])
        if len(matches) == 1:
            pairs.append((audio, matches[0]))
        elif not matches:
            problems.append(
                f'"{audio.filename}" has no lyrics file named "{stem}.txt" or "{stem}.lrc".'
            )
        else:
            names = ", ".join(sorted(m.filename for m in matches))
            problems.append(
                f'"{audio.filename}" matches more than one lyrics file ({names}); keep one of them.'
            )

    for stem, names in audio_stems.items():
        if len(names) > 1:
            problems.append(
                f'{len(names)} audio files share the name "{stem}" '
                f'({", ".join(names)}); rename them so each song is unique.'
            )

    for stem, files in by_stem.items():
        if stem not in audio_stems:
            names = ", ".join(sorted(f.filename for f in files))
            problems.append(f"Lyrics file {names} matches no audio file.")

    return pairs, problems


@app.post("/api/process")
async def start_process(
    background_tasks: BackgroundTasks,
    audio:       UploadFile = File(...),
    background:  Optional[UploadFile] = File(None),
    lyrics:      Optional[UploadFile] = File(None),
    lyrics_text: Optional[str] = Form(None),
    outro:       Optional[UploadFile] = File(None),
    outro_text:  str = Form("Thanks for watching!"),
    title:       str = Form(""),
    artist:      str = Form(""),
    font_name:   str = Form("NEDO"),
    font_size:   int = Form(90),
    bg_color:    str = Form("#000000"),
    stem_engine: str = Form("demucs"),
    stem_quality: str = Form("standard"),
    render_instrumental: bool = Form(True),
    word_highlight: bool = Form(True),
    language:    str = Form(""),
    active_color:   str = Form("#FFFFFF"),
    upcoming_color: str = Form("#FF0000"),
    sung_color:     str = Form("#FFFFFF"),
    lyric_style:    str = Form("classic"),
    style_options:  str = Form("{}"),
    use_colab:      bool = Form(False),
):
    _cleanup_old_outputs()
    _cleanup_old_alignments()
    try:
        style_opts = proc.parse_style_options(lyric_style, style_options)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    try:
        job_id, params = await _store_job(
            audio=audio,
            background=background,
            lyrics=lyrics,
            lyrics_text=lyrics_text,
            outro=outro,
            outro_text=outro_text,
            title=title,
            artist=artist,
            font_name=font_name,
            font_size=font_size,
            bg_color=bg_color,
            stem_engine=stem_engine,
            stem_quality=stem_quality,
            render_instrumental=render_instrumental,
            word_highlight=word_highlight,
            language=language,
            active_color=active_color,
            upcoming_color=upcoming_color,
            sung_color=sung_color,
            lyric_style=lyric_style,
            style_options=style_opts,
            use_colab=use_colab,
        )
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)

    background_tasks.add_task(_run_job, job_id, **params)
    return {"job_id": job_id}


@app.post("/api/process/batch")
async def start_batch(
    audios: list[UploadFile] = File(...),
    lyrics_files: Optional[list[UploadFile]] = File(None),
    background: Optional[UploadFile] = File(None),
    bg_color: str = Form("#000000"),
    font_name: str = Form("NEDO"),
    font_size: int = Form(90),
    stem_engine: str = Form("demucs"),
    stem_quality: str = Form("standard"),
    render_instrumental: bool = Form(True),
    word_highlight: bool = Form(True),
    language: str = Form(""),
    active_color: str = Form("#FFFFFF"),
    upcoming_color: str = Form("#FF0000"),
    sung_color: str = Form("#FFFFFF"),
    lyric_style: str = Form("classic"),
    style_options: str = Form("{}"),
    outro_text: str = Form("Thanks for watching!"),
    artist: str = Form(""),
    use_colab: bool = Form(False),
):
    """Queue one ordinary job per audio file, paired with its same-named lyrics.

    Every pair is validated before anything is queued: a missing or ambiguous
    match rejects the whole batch with the reasons, so a song never renders with
    another song's lyrics. Each accepted pair becomes a normal job with its own
    folders, history card and resume support.
    """
    audios = [a for a in audios if a and a.filename]
    if not audios:
        return JSONResponse({"error": "No audio files were uploaded."}, status_code=400)

    pairs, problems = pair_batch_files(audios, lyrics_files or [])
    if problems:
        return JSONResponse(
            {"error": "Nothing was queued. " + " ".join(problems), "problems": problems},
            status_code=400,
        )

    _cleanup_old_outputs()
    _cleanup_old_alignments()

    try:
        style_opts = proc.parse_style_options(lyric_style, style_options)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    created: list[tuple[str, dict]] = []
    try:
        for audio, lyrics in pairs:
            if background and background.filename:
                # One shared upload feeds every job, so rewind it each time.
                await background.seek(0)
            created.append(
                await _store_job(
                    audio=audio,
                    background=background,
                    lyrics=lyrics,
                    lyrics_text=None,
                    outro=None,
                    outro_text=outro_text,
                    title=Path(audio.filename).stem,
                    artist=artist,
                    font_name=font_name,
                    font_size=font_size,
                    bg_color=bg_color,
                    stem_engine=stem_engine,
                    stem_quality=stem_quality,
                    render_instrumental=render_instrumental,
                    word_highlight=word_highlight,
                    language=language,
                    active_color=active_color,
                    upcoming_color=upcoming_color,
                    sung_color=sung_color,
                    lyric_style=lyric_style,
                    style_options=style_opts,
                    use_colab=use_colab,
                )
            )
    except (ValueError, OSError) as exc:
        for job_id, _params in created:
            _jobs.pop(job_id, None)
            shutil.rmtree(UPLOAD_DIR / job_id, ignore_errors=True)
            shutil.rmtree(OUTPUT_DIR / job_id, ignore_errors=True)
        _persist_jobs()
        return JSONResponse(
            {"error": f"Batch rejected: {exc}", "problems": [str(exc)]},
            status_code=400,
        )

    for job_id, params in created:
        _schedule_job(job_id, **params)

    return {
        "queued": len(created),
        "jobs": [{"job_id": job_id, "title": params["title"]} for job_id, params in created],
    }


# ─── Job Runner ──────────────────────────────────────────────────────────────

def _set(job_id, *, step="", progress=0):
    job = _jobs.get(job_id)
    if job is None:
        return
    job.update(
        status="running",
        step=step,
        step_label=step,
        progress=progress,
        last_update_at=time.time(),
        error_code=None,
    )
    _persist_jobs()


def _with_progress(job_id, loop, span, fn, *args, **kwargs):
    """Call `fn` on this thread, showing its percentage and time left on the job.

    `span` is the slice of the overall progress bar this stage fills.
    """
    first: list = []

    def show(fraction: float, remaining: Optional[float]) -> None:
        job = _jobs.get(job_id)
        if job is None or job.get("status") != "running":
            return
        start, end = span
        text = f"{job.get('step_label', '')} {int(fraction * 100)}%"
        if remaining is not None:
            minutes = int(remaining // 60)
            text += f" · about {minutes} min left" if minutes else " · under a minute left"
        job.update(step=text, progress=int(start + fraction * (end - start)),
                   last_update_at=time.time())

    def report(fraction: float) -> None:
        now = time.monotonic()
        if not first or fraction < first[1]:
            first[:] = [now, fraction]  # a new command started
        done = fraction - first[1]
        remaining = (now - first[0]) * (1 - fraction) / done if done > 0.02 else None
        loop.call_soon_threadsafe(show, fraction, remaining)

    with progress.listen(report):
        return fn(*args, **kwargs)


def _valid_image(path: Path) -> bool:
    try:
        if not path.exists() or path.stat().st_size == 0:
            return False
        from PIL import Image
        with Image.open(path) as img:
            img.verify()
        return True
    except Exception:
        return False


def _valid_video(path: Path) -> bool:
    try:
        return (
            path.exists()
            and path.stat().st_size > 0
            and proc.get_media_duration(str(path)) > 0
        )
    except Exception:
        return False


def _lyrics_are_timed(path: Path) -> bool:
    """True when the lyrics file already carries timings, so alignment is skipped.

    Mirrors the check inside generate_lyrics_video: a first line with a start
    time means the file is timed (LRC/SRT) and the vocal stem is not needed to
    place the words.
    """
    try:
        parsed = proc.parse_lyrics(str(path))
    except Exception:
        return False
    return bool(parsed) and parsed[0][0] is not None


def _colab_process(job_id, loop, audio_path, lyrics_path, out_dir, language, quality):
    """Send one song to Colab, reporting its steps on the job card."""
    import aligners
    import colab_offload

    lines = [] if _lyrics_are_timed(lyrics_path) else [
        text for _, text in proc.parse_lyrics(str(lyrics_path))
    ]
    return colab_offload.process_song(
        audio_path, lines, out_dir,
        language=language or "",
        quality=quality,
        engine=aligners._engine(),
        on_step=lambda message: loop.call_soon_threadsafe(
            lambda: _set(job_id, step=f"{message}…", progress=15)
        ),
        cancelled=lambda: bool(_jobs.get(job_id, {}).get("cancel_requested")),
    )


async def _run_job(
    job_id: str,
    audio_path, lyrics_path, bg_path, outro_path,
    out_dir: Path,
    title: str,
    artist: str,
    font_name: str = "NEDO",
    font_size: int = 90,
    stem_engine: str = "demucs",
    stem_quality: str = "standard",
    render_instrumental: bool = True,
    word_highlight: bool = True,
    language: str = "en",
    active_color: str = "#FFFFFF",
    upcoming_color: str = "#FF0000",
    sung_color: str = "#FFFFFF",
    lyric_style: str = "classic",
    style_options: Optional[dict] = None,
    outro_text: str = "Thanks for watching!",
    resume: bool = False,
    use_colab: bool = False,
):
    audio_path = Path(audio_path)
    lyrics_path = Path(lyrics_path)
    bg_path = Path(bg_path)
    outro_path = Path(outro_path) if outro_path else None
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    gate = _get_gate()
    attempt = _jobs.get(job_id, {}).get("attempts", 1)
    # Waiting here leaves the job "queued" in the panel, with its queue position.
    slot = await gate.acquire()
    job = _jobs.get(job_id)
    if job is None or job.get("attempts", 1) != attempt or (
        job.get("status") == "error" and job.get("error_code") == "cancelled"
    ):
        # Removed while waiting (and perhaps resumed as a new task since).
        await gate.release(slot)
        return
    job.setdefault("attempts", 1)
    job["resumable"] = False
    job["slot"] = slot
    job["started_at"] = time.time()
    loop = asyncio.get_running_loop()

    def run(fn, *args, **kwargs):
        return loop.run_in_executor(None, lambda: fn(*args, **kwargs))

    def check_cancelled():
        if _jobs.get(job_id, {}).get("cancel_requested"):
            raise InterruptedError("Job cancelled by user")

    try:
        check_cancelled()
        # 1 — Thumbnail
        thumb_path = out_dir / "thumbnail.jpg"
        if resume and _valid_image(thumb_path):
            _set(job_id, step="Reusing thumbnail…", progress=5)
        else:
            _set(job_id, step="Generating YouTube thumbnail…", progress=5)
            await run(proc.generate_thumbnail, bg_path, thumb_path, title, artist, (1280, 720), font_name)

        check_cancelled()
        # 1.5 — Stem Separation
        # Stems are needed for the instrumental video and for the vocal track
        # lyric alignment reads. With the instrumental video switched off and
        # timings already in the lyrics file, nothing downstream uses them.
        need_stems = render_instrumental or not _lyrics_are_timed(lyrics_path)
        stem_warnings: list = []
        vocals_path = inst_audio_path = None
        if resume:
            stored_stems = job.get("stem_paths") or {}
            stored_vocals = stored_stems.get("vocals")
            stored_inst = stored_stems.get("instrumental")
            if stored_vocals and stored_inst:
                candidate_vocals = Path(stored_vocals)
                candidate_inst = Path(stored_inst)
                if candidate_vocals.exists() and candidate_inst.exists():
                    vocals_path, inst_audio_path = candidate_vocals, candidate_inst
                    _set(job_id, step="Reusing separated stems…", progress=25)
        if vocals_path is None and need_stems and stem_engine == "demucs":
            from stem_separator import cached_stems
            found = await run(cached_stems, audio_path, stem_quality, str(out_dir))
            if found:
                vocals_path, inst_audio_path = Path(found[0]), Path(found[1])
                job["stem_paths"] = {"vocals": found[0], "instrumental": found[1]}
                _set(job_id, step="Reusing vocals separated earlier…", progress=30)
        colab_alignment = None
        if use_colab and vocals_path is None and need_stems and stem_engine == "demucs":
            _set(job_id, step="Connecting to Colab…", progress=10)
            try:
                remote = await run(
                    _colab_process, job_id, loop, audio_path, lyrics_path, out_dir,
                    language, stem_quality,
                )
                vocals_path = Path(remote["vocals"])
                inst_audio_path = Path(remote["instrumental"])
                colab_alignment = remote["alignment"]
                job["stem_paths"] = {
                    "vocals": str(vocals_path),
                    "instrumental": str(inst_audio_path),
                }
                _set(job_id, step="Colab finished, stems received…", progress=30)
                from stem_separator import remember_stems
                await run(remember_stems, audio_path, stem_quality, str(vocals_path), str(inst_audio_path))
            except InterruptedError:
                raise
            except Exception as exc:
                # Anything wrong with Colab must not cost the song.
                print(f"[colab] Falling back to this computer: {exc}")
                job.setdefault("warnings", []).append(
                    f"Colab was not used ({exc}), so this song was processed on this computer."
                )
                _persist_jobs()

        if vocals_path is None and not need_stems:
            # The original mix stands in for the vocal track: generate_lyrics_video
            # only reads it to align untimed lyrics, and that is exactly the case
            # this branch excludes (timed lyrics + no instrumental video).
            _set(
                job_id,
                step="Skipping stem separation (timed lyrics, no instrumental video)…",
                progress=25,
            )
            vocals_path = inst_audio_path = audio_path
        elif vocals_path is None:
            _set(job_id, step="Separating stems (this may take a few minutes)…", progress=15)
            from stem_separator import separate_audio
            # Demucs has its own slot (LYRIC_STEM_CONCURRENCY), separate from
            # lyric alignment, so two songs can be in different stages at once.
            vocals_path, inst_audio_path = await run_stem(
                _with_progress, job_id, loop, (15, 30),
                separate_audio, audio_path, stem_engine, str(out_dir),
                stem_warnings, stem_quality,
            )
            # A warning means a fallback was used, which is not worth keeping.
            if stem_engine == "demucs" and not stem_warnings:
                from stem_separator import remember_stems
                await run(remember_stems, audio_path, stem_quality, str(vocals_path), str(inst_audio_path))
            job["stem_paths"] = {
                "vocals": str(vocals_path),
                "instrumental": str(inst_audio_path),
            }
            if stem_warnings:
                job.setdefault("warnings", []).extend(stem_warnings)
            _persist_jobs()

        if stem_engine == "none" and render_instrumental:
            # "None (Use original)" leaves no instrumental stem to render, so be
            # explicit that this file is the full mix rather than an instrumental.
            job.setdefault("warnings", []).append(
                "Stem separation is set to None, so the instrumental video contains the full mix."
            )

        check_cancelled()
        # 2 — Instrumental video (skipped when the user only wants lyrics)
        inst_path = out_dir / "instrumental.mp4"
        if render_instrumental:
            if resume and _valid_video(inst_path):
                _set(job_id, step="Reusing instrumental video…", progress=60)
            else:
                _set(job_id, step="Rendering instrumental video…", progress=35)
                await run(
                    _with_progress, job_id, loop, (35, 65),
                    proc.generate_instrumental_video,
                    bg_path, inst_audio_path, inst_path, outro_path, title, artist,
                    font_name,
                )

        check_cancelled()
        # 3 — Lyrics video
        lv_path = out_dir / "lyrics_video.mp4"
        if lv_path.exists() and not _valid_video(lv_path):
            try:
                lv_path.unlink()
            except OSError:
                pass
        _set(job_id, step="Rendering lyrics video…", progress=65)
        lyric_warnings: list = []
        timed = await run(
            _with_progress, job_id, loop, (65, 99),
            proc.generate_lyrics_video,
            bg_path, audio_path, vocals_path, lyrics_path, lv_path, outro_path, title, artist, font_name, font_size, word_highlight, language,
            active_color, upcoming_color, sung_color, lyric_style, outro_text,
            style_options=style_options or {},
            warnings=lyric_warnings,
            alignment_json=colab_alignment,
        )
        if lyric_warnings:
            job.setdefault("warnings", []).extend(lyric_warnings)

        # A cancel that arrived during the last stage must win over "complete".
        check_cancelled()
        srt_path = out_dir / "lyrics.srt"
        lrc_path = out_dir / "lyrics.lrc"
        now = time.time()
        job.update(
            status="complete",
            step="All files ready!",
            progress=100,
            error=None,
            error_code=None,
            resumable=False,
            finished_at=now,
            last_update_at=now,
            files={
                "lyrics_video":  str(lv_path),
                **({"instrumental": str(inst_path)} if render_instrumental else {}),
                "thumbnail":     str(thumb_path),
                **({"lyrics_srt": str(srt_path)} if srt_path.exists() else {}),
                **({"lyrics_lrc": str(lrc_path)} if lrc_path.exists() else {}),
            },
        )
        _persist_jobs()

        # ── Save alignment data for the Lyric Editor (non-fatal) ─────────
        try:
            # Copies audio + background into alignments/; that is tens of MB of
            # file IO, so keep it off the event loop.
            await run(
                _save_alignment_for_editor,
                job_id, audio_path, bg_path, out_dir,
                title, artist, font_name, font_size, word_highlight, language,
                active_color, upcoming_color, sung_color, lyric_style,
                style_options=style_options or {},
                timed=timed,
                vocals_path=vocals_path,
            )
            _save_jobs_store()
        except Exception as exc:
            import traceback
            traceback.print_exc()
            job.setdefault("warnings", []).append(
                f"Lyric Editor data could not be saved, so the editor is unavailable for this job ({exc})."
            )

        # Cleanup intermediate files in out_dir (keep SRT and LRC for download)
        keep_files = {lv_path.name, inst_path.name, thumb_path.name, "lyrics.srt", "lyrics.lrc"}
        for f in out_dir.iterdir():
            if f.is_file() and f.name not in keep_files:
                try:
                    f.unlink()
                except Exception:
                    pass

    except InterruptedError:
        now = time.time()
        job.update(
            status="error",
            step="Cancelled",
            error="Job was cancelled by the user.",
            error_code="cancelled",
            resumable=_can_resume(job),
            finished_at=now,
            last_update_at=now,
        )
        _persist_jobs()
    except proc.RenderTimeout as exc:
        # The message names the stage and LYRIC_RENDER_TIMEOUT, so show it.
        now = time.time()
        job.update(
            status="error",
            step="Failed",
            error=str(exc),
            error_code="timeout",
            resumable=_can_resume(job),
            finished_at=now,
            last_update_at=now,
        )
        _persist_jobs()
    except Exception as exc:
        import traceback
        traceback.print_exc()
        now = time.time()
        job.update(
            status="error",
            step="Failed",
            error="An internal error occurred during processing. Please try again.",
            error_code="failed",
            resumable=_can_resume(job),
            finished_at=now,
            last_update_at=now,
        )
        _persist_jobs()
    finally:
        # Keep uploads for failed/interrupted jobs so Resume can use them.
        if job.get("status") == "complete":
            shutil.rmtree(UPLOAD_DIR / job_id, ignore_errors=True)
        job.pop("slot", None)
        await gate.release(slot)
        _persist_jobs()


@app.get("/api/colab/status")
async def colab_status():
    """Whether a song sent to Colab right now would actually run there."""
    import colab_offload
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, colab_offload.check_ready)


@app.post("/api/settings/concurrency")
async def set_concurrency(request: Request):
    """Change how many songs render at once, from the concurrent-jobs panel.

    Raising the limit admits waiting songs immediately; lowering it lets the
    running ones finish first. The choice is saved for the next start.
    """
    try:
        payload = await request.json()
    except Exception:
        payload = None
    raw = payload.get("slots") if isinstance(payload, dict) else None
    try:
        requested = int(raw)
    except (TypeError, ValueError):
        return JSONResponse({"error": "Send a whole number of slots."}, status_code=400)
    if not MIN_JOB_SLOTS <= requested <= MAX_JOB_SLOTS:
        return JSONResponse(
            {"error": f"Use between {MIN_JOB_SLOTS} and {MAX_JOB_SLOTS} slots."},
            status_code=400,
        )

    os.environ["LYRIC_JOB_CONCURRENCY"] = str(requested)
    _save_settings(requested)
    gate = _get_gate()
    await gate.capacity_changed()
    queued = sum(
        1 for job in _jobs.values()
        if isinstance(job, dict) and job.get("status") == "queued"
    )
    return {"limit": requested, "running": gate.active, "queued": queued}


# ─── Status & Download ───────────────────────────────────────────────────────

@app.get("/api/jobs")
def get_jobs():
    """History view: every job except internal param/cancel bookkeeping.

    Public fields are chosen so the UI can build a job-history panel without
    ever receiving raw input paths or cancel-request state. Also reports the job
    slot capacity and each waiting job's queue position.
    """
    result: dict[str, dict] = {}
    for jid, job in _jobs.items():
        if not isinstance(job, dict):
            continue
        completed = job.get("status") == "complete"
        # Finished jobs whose outputs were cleaned up (a week after the render)
        # cannot be downloaded, edited or resumed, so they are not history.
        if completed and not _existing_outputs(job):
            continue
        # Expose title/artist from either the top-level job record (new jobs)
        # or from params (older persisted records that pre-date the top-level field).
        params = job.get("params") or {}
        exposable: dict[str, object] = {
            "status": job.get("status"),
            "step": job.get("step"),
            "progress": job.get("progress", 0),
            "slot": job.get("slot"),
            "started_at": job.get("started_at"),
            "queued_at": job.get("queued_at") or job.get("created_at"),
            "attempts": job.get("attempts", 1),
            "resumable": bool(job.get("resumable")),
            "error_code": job.get("error_code"),
            "title": job.get("title") or params.get("title") or "",
            "artist": job.get("artist") or params.get("artist") or "",
            "lyric_style": params.get("lyric_style") or "",
            "restyled": _rerender_jobs.get(f"{jid}_rs", {}).get("status") == "complete",
        }
        if job.get("error"):
            exposable["error"] = job["error"]
        exposable["created_at"] = job.get("created_at")
        exposable["last_update_at"] = job.get("last_update_at")
        if job.get("resumable"):
            exposable["finished_at"] = job.get("finished_at")
        if completed:
            job_files = job.get("files") or {}
            if isinstance(job_files, dict):
                available = _existing_outputs(job)
                exposable["files"] = list(job_files.keys())
                exposable["available_files"] = available
                exposable["has_downloads"] = bool(available)
            else:
                exposable["files"] = []
                exposable["available_files"] = []
                exposable["has_downloads"] = False
        else:
            exposable["has_downloads"] = False
            exposable["available_files"] = []
        result[jid] = exposable

    # Waiting songs are numbered so the UI can show "#2 in queue" instead of a
    # card that looks stuck at 0%.
    queued_order = sorted(
        (jid for jid, job in _jobs.items()
         if isinstance(job, dict) and job.get("status") == "queued"),
        key=lambda jid: _job_timestamp(_jobs[jid]),
    )
    for position, jid in enumerate(queued_order, start=1):
        result[jid]["queue_position"] = position

    running = sum(
        1 for job in _jobs.values()
        if isinstance(job, dict) and job.get("status") == "running"
    )
    return {
        "jobs": result,
        "slots": {
            "limit": _job_concurrency(),
            "min": MIN_JOB_SLOTS,
            "max": MAX_JOB_SLOTS,
            "running": running,
            "queued": len(queued_order),
        },
    }

@app.delete("/api/jobs/{job_id}")
async def cancel_job(job_id: str):
    job = _jobs.get(job_id)
    if job is None:
        return JSONResponse({"error": "Not found"}, status_code=404)
    if job.get("status") in ("complete", "error"):
        return JSONResponse({"error": "Job already finished"}, status_code=409)
    # Stages check this flag between steps; a running ffmpeg/demucs call finishes first.
    job["cancel_requested"] = True
    if job.get("status") == "queued":
        # Nothing is running yet, so there is nothing to wait for.
        now = time.time()
        job.update(
            status="error",
            step="Cancelled",
            error="Job was cancelled by the user.",
            error_code="cancelled",
            resumable=_can_resume(job),
            finished_at=now,
            last_update_at=now,
        )
        _persist_jobs()
        return {"success": True, "status": "cancelled"}
    return {"success": True, "status": "cancelling"}


def _cancelled_but_still_running(job: dict) -> bool:
    """A user hit Stop, but the runner has not yet caught the flag."""
    return job.get("status") == "running" and job.get("cancel_requested")


@app.post("/api/jobs/{job_id}/resume")
def resume_job(job_id: str, background_tasks: BackgroundTasks):
    """Re-queue a failed, cancelled, or interrupted job from its saved inputs."""
    job = _jobs.get(job_id)
    if job is None:
        return JSONResponse({"error": "Not found"}, status_code=404)

    if _cancelled_but_still_running(job):
        return JSONResponse(
            {"error": "The job is still cancelling. Resume it once the Stop finishes."},
            status_code=409,
        )
    if job.get("status") not in ("error", "interrupted", "cancelled"):
        return JSONResponse({"error": "Job is not in a resumable state"}, status_code=409)

    if job.get("status") == "cancelled" and not job.get("resumable") and job.get("params"):
        # The runner hasn't written a resumable flag yet for cancelled jobs; infer it
        # from whether the inputs still exist so the user can resume cancelled work.
        job["resumable"] = not _missing_job_inputs(job)

    missing = _missing_job_inputs(job)
    if missing:
        job["resumable"] = False
        _persist_jobs()
        return JSONResponse(
            {"error": "Cannot resume: input files were removed.", "missing": missing},
            status_code=410,
        )
    if not job.get("resumable") or not job.get("params"):
        return JSONResponse({"error": "This job cannot be resumed."}, status_code=409)

    now = time.time()
    job.update(
        status="queued",
        step="Queued to resume…",
        progress=0,
        error=None,
        error_code=None,
        cancel_requested=False,
        resumable=False,
        resumed_at=now,
        last_update_at=now,
        attempts=int(job.get("attempts", 1)) + 1,
    )
    job.pop("finished_at", None)
    _persist_jobs()
    background_tasks.add_task(_run_job, job_id, resume=True, **job["params"])
    return {"job_id": job_id, "status": "queued", "attempts": job["attempts"]}


@app.get("/api/status/{job_id}")
def get_status(job_id: str):
    if job_id not in _jobs:
        return JSONResponse({"error": "Not found"}, status_code=404)
    j = _jobs[job_id]
    resp = {
        k: v for k, v in j.items()
        if k not in ("files", "params", "cancel_requested", "stem_paths", "alignment_path")
    }
    if j.get("status") == "complete":
        resp["files"] = list(j["files"].keys())
    return resp


@app.get("/api/download/{job_id}/{file_key}")
def download(job_id: str, file_key: str):
    if job_id not in _jobs or _jobs[job_id].get("status") != "complete":
        return JSONResponse({"error": "Not ready"}, status_code=404)
    files = _jobs[job_id].get("files", {})
    if file_key not in files:
        return JSONResponse({"error": "Unknown file"}, status_code=404)
    path = Path(files[file_key])
    if not path.exists():
        # Outputs are removed a week after the job, but the job record is kept.
        return JSONResponse({"error": "Output expired. Run the job again."}, status_code=410)
    _mime_map = {
        ".mp4": "video/mp4",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".srt": "text/plain",
        ".lrc": "text/plain",
        ".json": "application/json",
    }
    media = _mime_map.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(path, media_type=media, filename=path.name)


@app.post("/api/repostflow/{job_id}")
def send_to_repostflow(job_id: str):
    """Copy the newest lyrics video, with its details, into RepostFlow's folder."""
    if not _valid_job_id(job_id) or job_id not in _jobs or _jobs[job_id].get("status") != "complete":
        return JSONResponse({"error": "Job not found or not complete."}, status_code=404)
    job = _jobs[job_id]
    files = job.get("files") or {}

    renders = [files.get("lyrics_video")]
    # A re-render or restyle replaces the original; never send a half-written one.
    for suffix, name in (("rr", "lyrics_video_corrected.mp4"), ("rs", "lyrics_video_restyled.mp4")):
        state = (_rerender_jobs.get(f"{job_id}_{suffix}") or {}).get("status")
        if state in ("queued", "running"):
            return JSONResponse(
                {"error": "A new render is still running. Send it when it finishes."},
                status_code=409,
            )
        if state != "error":
            renders.append(str(OUTPUT_DIR / job_id / name))
    renders = [Path(p) for p in renders if p and Path(p).is_file()]
    if not renders:
        return JSONResponse({"error": "Output expired. Run the job again."}, status_code=410)

    thumbnail = files.get("thumbnail")
    try:
        return repost_export.export(
            max(renders, key=lambda p: p.stat().st_mtime),
            Path(thumbnail) if thumbnail else None,
            job.get("title") or "", job.get("artist") or "", job_id,
        )
    except OSError as exc:
        print(f"[repostflow] export failed: {exc}")
        return JSONResponse({"error": "Could not copy the video to the folder."}, status_code=500)


@app.get("/api/jobs/{job_id}/download-all")
def download_all(job_id: str):
    """Bundle all available rendered files into a single ZIP for one-click download."""
    if job_id not in _jobs or _jobs[job_id].get("status") != "complete":
        return JSONResponse({"error": "Job not found or not complete"}, status_code=404)
    job = _jobs[job_id]
    files = job.get("files", {})
    existing_files: list[tuple[str, Path]] = []
    for key, path_str in files.items():
        p = Path(path_str)
        if p.exists():
            existing_files.append((p.name, p))

    # Also include re-rendered and restyled videos, unless unfinished or failed.
    out_dir = OUTPUT_DIR / job_id
    for suffix, name in (("rr", "lyrics_video_corrected.mp4"), ("rs", "lyrics_video_restyled.mp4")):
        state = (_rerender_jobs.get(f"{job_id}_{suffix}") or {}).get("status")
        extra = out_dir / name
        if (state not in ("queued", "running", "error") and extra.exists()
                and not any(existing == name for existing, _ in existing_files)):
            existing_files.append((name, extra))

    if not existing_files:
        return JSONResponse(
            {"error": "Outputs expired or not available on disk. Please generate again."},
            status_code=410,
        )

    title = (job.get("title") or "").strip()
    artist = (job.get("artist") or "").strip()
    if artist and title:
        base_name = f"{artist} - {title}"
    elif title or artist:
        base_name = title or artist
    else:
        base_name = f"lyrics_{job_id[:8]}"
    safe_base = re.sub(r'[^\w\s.\-]', '_', base_name).strip() or "lyrics_bundle"
    zip_filename = f"{safe_base}.zip"

    out_dir.mkdir(parents=True, exist_ok=True)
    # One ZIP per request: two simultaneous downloads of the same job must not
    # overwrite each other mid-stream. The file disappears after the response.
    zip_path = out_dir / f"_bundle_{uuid.uuid4().hex}.zip"
    try:
        # MP4/JPEG are already compressed: deflating them costs CPU and saves
        # almost nothing on a multi-hundred-MB bundle.
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
            for arcname, p in existing_files:
                zf.write(p, arcname=arcname)
    except Exception as exc:
        zip_path.unlink(missing_ok=True)
        return JSONResponse({"error": f"Could not build the ZIP: {exc}"}, status_code=500)

    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename=zip_filename,
        background=BackgroundTask(zip_path.unlink, missing_ok=True),
    )


@app.get("/api/lyrics")
def fetch_lyrics_endpoint(title: str = "", artist: str = ""):
    title, artist = title.strip(), artist.strip()
    if not title:
        return JSONResponse({"error": "Title is required."}, status_code=400)
    result, errors = lf.fetch_lyrics(title, artist)
    if result is None:
        return JSONResponse({"found": False, "errors": errors}, status_code=404)
    return {"found": True, **result, "errors": errors}


# ─── YouTube → MP3 ───────────────────────────────────────────────────────────

# {job_id: {"status", "step", "error", "title", "artist", "filename", "file"}}
_yt_jobs: dict[str, dict] = {}


def _cleanup_youtube() -> None:
    """Remove YouTube downloads older than an hour, with their job records."""
    if not YT_DIR.exists():
        return
    now = time.time()
    for d in YT_DIR.iterdir():
        if d.is_dir() and now - d.stat().st_mtime > 3600:
            shutil.rmtree(d, ignore_errors=True)
            _yt_jobs.pop(d.name, None)


def _run_youtube_job(job_id: str, url: str) -> None:
    """Background task: download the audio and record the result on the job."""
    job = _yt_jobs[job_id]
    job.update(status="running", step="Downloading audio…")
    try:
        result = yt.download_mp3(url, YT_DIR / job_id)
        job.update(
            status="complete", step="Done!",
            title=result["title"], artist=result["artist"],
            filename=result["filename"], file=str(result["path"]),
        )
    except yt.YoutubeError as exc:
        job.update(status="error", step="Failed", error=str(exc))
    except Exception:
        import traceback; traceback.print_exc()
        job.update(status="error", step="Failed", error="Download failed. Please try again.")


@app.post("/api/youtube")
def start_youtube(background_tasks: BackgroundTasks, url: str = Form(...)):
    try:
        url = yt.validate_url(url)
    except yt.YoutubeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    _cleanup_youtube()
    job_id = uuid.uuid4().hex
    _yt_jobs[job_id] = {"status": "queued", "step": "Queued", "error": None}
    background_tasks.add_task(_run_youtube_job, job_id, url)
    return {"job_id": job_id}


@app.get("/api/youtube/{job_id}")
def get_youtube_status(job_id: str):
    if job_id not in _yt_jobs:
        return JSONResponse({"error": "Not found"}, status_code=404)
    return {k: v for k, v in _yt_jobs[job_id].items() if k != "file"}


@app.get("/api/youtube/{job_id}/file")
def get_youtube_file(job_id: str):
    job = _yt_jobs.get(job_id)
    if job is None or job.get("status") != "complete":
        return JSONResponse({"error": "Not ready"}, status_code=404)
    path = Path(job["file"])
    if not path.exists():
        return JSONResponse({"error": "File missing"}, status_code=404)
    return FileResponse(path, media_type="audio/mpeg", filename=job["filename"])


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _safe(name: Optional[str], fallback: str, limit: int = 80) -> str:
    if not name:
        return fallback
    # keep only the last part and sanitise
    cleaned = re.sub(r"[^\w.\-]", "_", Path(name).name)
    cleaned = re.sub(r"\.{2,}", ".", cleaned).lstrip(".")
    if len(cleaned) > limit:
        suffix = Path(cleaned).suffix[:16]
        cleaned = cleaned[: limit - len(suffix)] + suffix
    return cleaned or fallback


# Job ids are used as file names in alignments/, so anything that could be a
# path separator (or `..`) must never reach those endpoints. Windows decodes
# %5C to a backslash inside a single path segment, so a slash check is not enough.
# Letters and digits of any language, because song names end up in the id. With
# no separator or colon possible, an id is always a single file name part.
_JOB_ID_RE = re.compile(r"[\w.\-]{1,255}")


def _valid_job_id(job_id: str) -> bool:
    """True when `job_id` is a plain id this app could have generated."""
    return bool(_JOB_ID_RE.fullmatch(job_id or "")) and bool(job_id.strip("."))


# ─── Lyric Editor Endpoints ───────────────────────────────────────────────────

@app.get("/alignment/{job_id}")
def get_alignment(job_id: str):
    """Return alignment segments for the Lyric Editor (corrected > original)."""
    if not _valid_job_id(job_id):
        return JSONResponse({"error": "Invalid job id."}, status_code=400)
    corrected = ALIGN_DIR / f"{job_id}_alignment_corrected.json"
    original  = ALIGN_DIR / f"{job_id}_alignment.json"
    path = corrected if corrected.exists() else original
    if not path.exists():
        return JSONResponse({"error": "Alignment not found"}, status_code=404)
    try:
        return JSONResponse(json.loads(path.read_text(encoding="utf-8")))
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/alignment_audio/{job_id}")
def get_alignment_audio(job_id: str):
    """Serve the full audio (with vocals) for the editor preview."""
    if not _valid_job_id(job_id):
        return JSONResponse({"error": "Invalid job id."}, status_code=400)
    corrected = ALIGN_DIR / f"{job_id}_alignment_corrected.json"
    original  = ALIGN_DIR / f"{job_id}_alignment.json"
    path = corrected if corrected.exists() else original
    if not path.exists():
        return JSONResponse({"error": "Alignment not found"}, status_code=404)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        audio_path = Path(data.get("audio_path", ""))
        if not audio_path.exists():
            return JSONResponse({"error": "Audio file not found"}, status_code=404)
        _audio_mime = {
            ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac",
            ".wav": "audio/wav",  ".ogg": "audio/ogg", ".flac": "audio/flac",
        }
        media_type = _audio_mime.get(audio_path.suffix.lower(), "audio/mpeg")
        return FileResponse(audio_path, media_type=media_type)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/alignment_bg/{job_id}")
def get_alignment_bg(job_id: str):
    """The job's background as a still image, for the editor preview.

    It comes from the editor's own copy, so the preview works without the
    instrumental video and after the rendered outputs have been cleaned up.
    """
    if not _valid_job_id(job_id):
        return JSONResponse({"error": "Invalid job id."}, status_code=400)
    original = ALIGN_DIR / f"{job_id}_alignment.json"
    if not original.exists():
        return JSONResponse({"error": "Alignment not found"}, status_code=404)
    try:
        data = json.loads(original.read_text(encoding="utf-8"))
        bg = Path(data.get("bg_path") or "")
        if not bg.is_file():
            return JSONResponse({"error": "Background not found"}, status_code=404)
        if proc.is_video_file(bg):
            frame = bg.with_name("bg_poster.jpg")
            if not frame.is_file():
                proc.extract_video_frame(bg, frame)
            bg = frame
        return FileResponse(bg)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


def _valid_timed_segments(segments) -> bool:
    """True when every segment (and word) carries finite numeric start/end.

    A null or NaN timestamp makes generate_ass raise, which used to turn a
    mistyped editor cell into a permanently un-renderable alignment file.
    """
    if not isinstance(segments, list):
        return False

    def finite(value) -> bool:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        return math.isfinite(float(value))

    for seg in segments:
        if not isinstance(seg, dict):
            return False
        if not (finite(seg.get("start")) and finite(seg.get("end"))):
            return False
        # A line that ends before it starts makes generate_ass emit a negative
        # duration, which FFmpeg renders as a line that never appears.
        if float(seg["end"]) < float(seg["start"]):
            return False
        if not isinstance(seg.get("text"), str):
            return False
        words = seg.get("words")
        if words is None:
            continue
        if not isinstance(words, list):
            return False
        for word in words:
            if not isinstance(word, dict):
                return False
            if "start" in word and not finite(word["start"]):
                return False
            if "end" in word and not finite(word["end"]):
                return False
    return True


@app.patch("/alignment/{job_id}")
async def patch_alignment(job_id: str, request: Request):
    """Save editor-corrected segments. Body: {segments: [...], active_color?, upcoming_color?, sung_color?}."""
    if not _valid_job_id(job_id):
        return JSONResponse({"error": "Invalid job id."}, status_code=400)
    original = ALIGN_DIR / f"{job_id}_alignment.json"
    if not original.exists():
        return JSONResponse({"error": "Original alignment not found"}, status_code=404)
    try:
        body     = await request.json()
        segments = body.get("segments", [])
        if not _valid_timed_segments(segments):
            return JSONResponse(
                {
                    "error": (
                        "Every segment needs text and a numeric start/end, "
                        "with the end at or after the start."
                    )
                },
                status_code=400,
            )
        # Start from the newest saved state so a save that only changes part of
        # the payload (say, colours) does not drop an earlier style change.
        corrected = ALIGN_DIR / f"{job_id}_alignment_corrected.json"
        source = corrected if corrected.exists() else original
        base     = json.loads(source.read_text(encoding="utf-8"))
        base["segments"] = segments
        # Persist any color overrides sent from the editor
        for key, fallback in (("active_color", "#FFFFFF"),
                              ("upcoming_color", "#FF0000"),
                              ("sung_color", "#FFFFFF")):
            if key in body:
                base[key] = _safe_preview_colour(body[key], base.get(key) or fallback)
        if "lyric_style" in body:
            style_id = str(body.get("lyric_style") or "classic")
            if style_id not in proc.STYLE_SPECS:
                return JSONResponse({"error": "Unknown lyric style."}, status_code=400)
            base["lyric_style"] = style_id
        if "style_options" in body:
            base["style_options"] = proc.sanitize_style_options(
                base.get("lyric_style", "classic"), body["style_options"],
            )
        corrected.write_text(json.dumps(base, indent=2), encoding="utf-8")
        _save_jobs_store()
        return {"saved": True}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/realign/{job_id}")
async def realign_job(job_id: str, request: Request):
    """Re-run alignment on the job's audio using the selected aligner engine."""
    if not _valid_job_id(job_id):
        return JSONResponse({"error": "Invalid job id."}, status_code=400)
    original = ALIGN_DIR / f"{job_id}_alignment.json"
    if not original.exists():
        return JSONResponse({"error": "Alignment not found"}, status_code=404)
    try:
        body = await request.json()
        engine = str(body.get("engine") or "auto").strip().lower()
        allowed = {"auto", "whisperx", "combo", "forced", "aeneas"}
        if engine not in allowed:
            return JSONResponse({"error": f"Unknown engine: {engine}"}, status_code=400)

        corrected = ALIGN_DIR / f"{job_id}_alignment_corrected.json"
        source = corrected if corrected.exists() else original
        base = json.loads(source.read_text(encoding="utf-8"))

        audio_path = str(base.get("audio_path") or "")
        if not audio_path or not Path(audio_path).exists():
            return JSONResponse({"error": "Source audio not found"}, status_code=404)

        segs_in = body.get("segments") or base.get("segments") or []
        # The outro caption is not sung, so it keeps its place instead of being
        # aligned. Only jobs with an outro store combined audio; that identifies
        # the caption in alignments saved before it was flagged.
        outro = [s for s in segs_in if s.get("outro")]
        if (not outro and len(segs_in) > 1
                and Path(audio_path).stem == "audio_combined"):
            outro = [{**segs_in[-1], "outro": True}]
            segs_in = segs_in[:-1]
        sung = [s for s in segs_in
                if not s.get("outro") and str(s.get("text") or "").strip()]
        lines = [" ".join(str(s["text"]).split()) for s in sung]
        if not lines:
            return JSONResponse({"error": "No lyric text to align"}, status_code=400)

        job_dir = ALIGN_DIR / job_id
        job_dir.mkdir(exist_ok=True)
        lyrics_file = job_dir / "realign_lyrics.txt"
        out_json = job_dir / "realign_out.json"
        lyrics_file.write_text("\n".join(lines), encoding="utf-8")
        language = base.get("language") or None
        # The isolated voice is far easier to align than the full mix.
        vocals = str(base.get("vocals_path") or "")
        align_source = vocals if vocals and Path(vocals).exists() else audio_path

        def _do_align():
            import aligners
            out_json.unlink(missing_ok=True)
            with aligners.align_stage():
                if engine == "auto":
                    return aligners._align_cascade(align_source, str(lyrics_file), str(out_json), language)
                if engine == "aeneas":
                    from aligners.alignment_aeneas import align as aeneas_align
                    return aeneas_align(align_source, str(lyrics_file), str(out_json), language=None)
                return aligners._run_engine(engine, align_source, str(lyrics_file), str(out_json), language)

        res_path = await asyncio.to_thread(_do_align)
        if not res_path or not Path(res_path).exists():
            return JSONResponse({"error": f"{engine} alignment produced no output"}, status_code=500)

        from aligners import parse_alignment_json
        timed = parse_alignment_json(str(res_path))
        if not timed:
            # Never replace good lines with nothing.
            return JSONResponse({"error": f"{engine} alignment returned no lines; nothing was changed."},
                                status_code=500)
        used = proc.alignment_engine(res_path)
        if used == "heuristic":
            return JSONResponse({"error": "No alignment model could run, so your timings were kept."},
                                status_code=500)
        timed = await asyncio.to_thread(proc.correct_late_start, timed, align_source, used)
        new_segs = []
        for idx, s in enumerate(timed):
            segment = {
                "index": idx,
                "start": round(float(s["start"]), 3),
                "end": round(float(s["end"]), 3),
                "text": str(s.get("text", "")).strip(),
                "words": s.get("words") or [],
                "x_offset": 0,
                "y_offset": 0,
            }
            _mark_doubtful(segment, s)
            new_segs.append(segment)

        # Positions the user dragged survive when the lines still match up.
        if len(new_segs) == len(sung):
            for new, old in zip(new_segs, sung):
                new["x_offset"] = old.get("x_offset", 0)
                new["y_offset"] = old.get("y_offset", 0)
        if outro:
            outro_start = min(float(s["start"]) for s in outro)
            for new in new_segs:
                if new["start"] < outro_start < new["end"]:
                    new["end"] = outro_start
            for item in outro:
                new_segs.append({**item, "index": len(new_segs)})

        base["segments"] = new_segs
        corrected.write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")
        return JSONResponse({"ok": True, "segments": new_segs, "engine": engine})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/rerender/{job_id}")
async def start_rerender(job_id: str, background_tasks: BackgroundTasks):
    """Trigger a re-render using the (possibly corrected) alignment."""
    if not _valid_job_id(job_id):
        return JSONResponse({"error": "Invalid job id."}, status_code=400)
    corrected = ALIGN_DIR / f"{job_id}_alignment_corrected.json"
    original  = ALIGN_DIR / f"{job_id}_alignment.json"
    path      = corrected if corrected.exists() else original
    if not path.exists():
        return JSONResponse({"error": "Alignment not found"}, status_code=404)
    try:
        align_data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

    rerender_id = f"{job_id}_rr"
    running = _rerender_jobs.get(rerender_id)
    if running and running.get("status") in ("queued", "running"):
        # Both runs would share this status record and the same output file.
        return JSONResponse(
            {
                "error": "A re-render for this job is already running.",
                "rerender_id": rerender_id,
            },
            status_code=409,
        )
    _rerender_jobs[rerender_id] = {
        "status": "queued", "step": "Queued", "progress": 0, "error": None,
    }
    _persist_rerender_jobs()
    background_tasks.add_task(_run_rerender, rerender_id, align_data)
    return {"rerender_id": rerender_id}


@app.get("/rerender_status/{rerender_id}")
def get_rerender_status(rerender_id: str):
    if rerender_id not in _rerender_jobs:
        return JSONResponse({"error": "Not found"}, status_code=404)
    return _rerender_jobs[rerender_id]


@app.get("/api/download_corrected/{rerender_id}")
def download_corrected(rerender_id: str):
    if rerender_id not in _rerender_jobs:
        return JSONResponse({"error": "Not found"}, status_code=404)
    j = _rerender_jobs[rerender_id]
    if j.get("status") != "complete":
        return JSONResponse({"error": "Not ready"}, status_code=404)
    path = Path(j["output_path"])
    if not path.exists():
        return JSONResponse({"error": "File missing"}, status_code=404)
    return FileResponse(path, media_type="video/mp4", filename="lyrics_video_corrected.mp4")


# ─── Batch restyle ─────────────────────────────────────────────────────────

_RESTYLE_MAX = 10


def _restyle_overrides(body: dict) -> dict:
    """Style/colour overrides shared by every job in one restyle batch."""
    style_id = str(body.get("lyric_style") or "classic")
    if style_id not in proc.STYLE_SPECS:
        raise ValueError("Unknown lyric style.")
    overrides = {
        "lyric_style": style_id,
        "style_options": proc.parse_style_options(style_id, body.get("style_options")),
    }
    if "font_name" in body:
        overrides["font_name"] = _safe_preview_font(body.get("font_name"))
    if "font_size" in body:
        try:
            overrides["font_size"] = max(10, min(150, int(body.get("font_size") or 90)))
        except (TypeError, ValueError):
            overrides["font_size"] = 90
    for key, fallback in (("active_color", "#FFFFFF"),
                          ("upcoming_color", "#FF0000"),
                          ("sung_color", "#FFFFFF")):
        if key in body:
            overrides[key] = _safe_preview_colour(body.get(key), fallback)
    if "word_highlight" in body:
        overrides["word_highlight"] = bool(body.get("word_highlight"))
    return overrides


@app.post("/api/jobs/restyle")
async def restyle_jobs(request: Request, background_tasks: BackgroundTasks):
    """Re-render finished jobs with a different style, leaving originals intact."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "Expected a JSON object."}, status_code=400)

    job_ids = body.get("job_ids")
    if not isinstance(job_ids, list) or not job_ids:
        return JSONResponse({"error": "Pick at least one finished video."}, status_code=400)
    job_ids = [str(job_id) for job_id in job_ids]
    if len(job_ids) > _RESTYLE_MAX:
        return JSONResponse(
            {"error": f"Pick at most {_RESTYLE_MAX} videos at a time."}, status_code=400,
        )
    try:
        overrides = _restyle_overrides(body)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    queued: list[str] = []
    skipped: list[dict] = []
    for job_id in job_ids:
        if not _valid_job_id(job_id) or job_id not in _jobs:
            skipped.append({"job_id": job_id, "reason": "Unknown job."})
            continue
        job = _jobs[job_id]
        if job.get("status") != "complete":
            skipped.append({"job_id": job_id, "reason": "Only finished videos can be restyled."})
            continue

        corrected = ALIGN_DIR / f"{job_id}_alignment_corrected.json"
        original = ALIGN_DIR / f"{job_id}_alignment.json"
        path = corrected if corrected.exists() else original
        if not path.exists():
            skipped.append({"job_id": job_id, "reason": "No alignment stored for this job."})
            continue

        rerender_id = f"{job_id}_rs"
        running = _rerender_jobs.get(rerender_id)
        if running and running.get("status") in ("queued", "running"):
            skipped.append({"job_id": job_id, "reason": "Already restyling."})
            continue

        try:
            align_data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            skipped.append({"job_id": job_id, "reason": "Alignment could not be read."})
            continue
        if not _valid_timed_segments(align_data.get("segments")):
            skipped.append({"job_id": job_id, "reason": "Alignment has invalid times."})
            continue

        align_data.update(overrides)
        _rerender_jobs[rerender_id] = {
            "status": "queued", "step": "Queued", "progress": 0, "error": None,
        }
        background_tasks.add_task(
            _run_rerender, rerender_id, align_data,
            "lyrics_video_restyled.mp4", f"/api/download_restyled/{job_id}",
        )
        queued.append(job_id)

    _persist_rerender_jobs()
    if not queued:
        return JSONResponse(
            {"error": "Nothing to restyle.", "queued": [], "skipped": skipped},
            status_code=400,
        )
    return {"queued": queued, "skipped": skipped, "style_id": overrides["lyric_style"]}


@app.get("/api/download_restyled/{job_id}")
def download_restyled(job_id: str):
    if not _valid_job_id(job_id):
        return JSONResponse({"error": "Invalid job id."}, status_code=400)
    job = _rerender_jobs.get(f"{job_id}_rs")
    if not job or job.get("status") != "complete":
        return JSONResponse({"error": "Not ready"}, status_code=404)
    path = Path(job["output_path"])
    if not path.exists():
        return JSONResponse({"error": "File missing"}, status_code=404)
    return FileResponse(path, media_type="video/mp4", filename="lyrics_video_restyled.mp4")


async def _run_rerender(rerender_id: str, align_data: dict,
                        output_name: str = "lyrics_video_corrected.mp4",
                        download_url: Optional[str] = None) -> None:
    """Background task: generate corrected ASS then call FFmpeg."""
    job  = _rerender_jobs[rerender_id]
    loop = asyncio.get_running_loop()

    def run(fn, *args, **kwargs):
        return loop.run_in_executor(None, lambda: fn(*args, **kwargs))

    try:
        segments = align_data.get("segments")
        if not _valid_timed_segments(segments):
            job.update(
                status="error", step="Failed",
                error=(
                    "This alignment has missing or non-numeric start/end times. "
                    "Fix them in the editor and save again."
                ),
            )
            return
        job.update(status="running", step="Rendering corrected lyrics video…", progress=10)
        out_dir        = Path(align_data["out_dir"])
        bg_path        = align_data["bg_path"]
        audio_path     = align_data["audio_path"]
        font_name      = align_data.get("font_name",      "NEDO")
        font_size      = align_data.get("font_size",      90)
        active_color   = align_data.get("active_color",   "#FFFFFF")
        upcoming_color = align_data.get("upcoming_color", "#FF0000")
        sung_color     = align_data.get("sung_color",     "#FFFFFF")
        lyric_style    = align_data.get("lyric_style",    "classic")
        style_options  = align_data.get("style_options") or {}
        word_highlight = bool(align_data.get("word_highlight", True))
        out_dir.mkdir(parents=True, exist_ok=True)
        output_path = out_dir / output_name

        # Share the two render slots with normal jobs instead of stacking a
        # third FFmpeg encode on top of them.
        job.update(step="Waiting for a free render slot…", progress=20)
        gate = _get_gate()
        slot = await gate.acquire()
        try:
            job.update(step="Rendering corrected lyrics video…", progress=30)
            await run(
                proc.rerender_lyrics_video,
                bg_path, audio_path, segments, output_path, font_name, font_size,
                active_color, upcoming_color, sung_color, lyric_style, word_highlight,
                style_options,
            )
        finally:
            await gate.release(slot)

        job.update(
            status="complete", step="Done!", progress=100,
            download_url=download_url or f"/api/download_corrected/{rerender_id}",
            output_path=str(output_path), finished_at=time.time(),
        )
    except Exception as exc:
        import traceback; traceback.print_exc()
        job.update(
            status="error", step="Failed", error=str(exc), finished_at=time.time()
        )
    finally:
        _persist_rerender_jobs()
