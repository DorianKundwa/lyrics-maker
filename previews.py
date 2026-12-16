"""Lyric style previews and saved style presets: routes, cache and pruning."""

import asyncio
import hashlib
import io
import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse

import processor as proc

BASE_DIR = Path(__file__).parent
PREVIEW_DIR = BASE_DIR / "previews"
PREVIEW_DIR.mkdir(exist_ok=True)

router = APIRouter()

# Bump when the sample script or render settings change: the version is part of
# the folder name, so a bump makes every older clip identifiable and prunable.
PREVIEW_VERSION = 1
_PREVIEW_MAX_FILES = 80
_PREVIEW_MAX_AGE = 7 * 24 * 60 * 60
_PREVIEW_TMP_AGE = 60 * 60
_PREVIEW_MAX_QUEUED = 8
_PREVIEW_MEDIA_MAX = 8 * 1024 * 1024
_PREVIEW_MEDIA_FILES = 20
_PREVIEW_NAME_RE = re.compile(r"^v\d+-[0-9a-f]{20}\.mp4$")

# ─── Style preview cache ──────────────────────────────────────────

_preview_locks: dict[str, asyncio.Lock] = {}
_preview_gate: Optional[asyncio.Semaphore] = None
_preview_asset_lock = threading.Lock()
_preview_waiting = 0          # renders in flight or queued, for the 429 cap
_preview_pruned = False       # first request sweeps old versions and leftovers


def _get_preview_gate() -> asyncio.Semaphore:
    """One preview render at a time; they are small but there is no queue UI."""
    global _preview_gate
    if _preview_gate is None:
        _preview_gate = asyncio.Semaphore(1)
    return _preview_gate


def _preview_dir() -> Path:
    """Current-version clip folder, created on demand (tests repoint PREVIEW_DIR)."""
    path = PREVIEW_DIR / f"v{PREVIEW_VERSION}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _preview_tmp_dir() -> Path:
    """Scratch space for renders; nothing here is ever served."""
    path = PREVIEW_DIR / "tmp"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _preview_media_dir() -> Path:
    """User-supplied backdrops, content-addressed and normalised to 1920x1080."""
    path = PREVIEW_DIR / "_media"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _safe_preview_font(name) -> str:
    """Font names land in the ASS header, so strip anything structural."""
    cleaned = re.sub(r"[{},\r\n]", "", str(name or ""))[:40].strip()
    return cleaned or "NEDO"


def _safe_preview_colour(value, fallback: str) -> str:
    text = str(value or "").strip()
    return text if re.fullmatch(r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?", text) else fallback


def _style_preview_key(payload: dict) -> str:
    raw = json.dumps({"v": PREVIEW_VERSION, **payload},
                     sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _preview_clip_ok(path: Path) -> bool:
    """Cheap sanity check before treating a file as a usable cache entry."""
    try:
        return path.is_file() and path.stat().st_size > 4096
    except OSError:
        return False


def _valid_jpeg(path: Path) -> bool:
    try:
        from PIL import Image
        with Image.open(path) as image:
            image.verify()
        return True
    except Exception:
        return False


def _preview_assets() -> Path:
    """Fixed dark backdrop for samples, generated once and atomically.

    A half-written JPEG would poison every later preview, so the image is built
    in a temporary file and moved into place; an unreadable file is rebuilt.
    """
    assets = PREVIEW_DIR / "_assets"
    assets.mkdir(parents=True, exist_ok=True)
    bg = assets / "sample_bg.jpg"
    with _preview_asset_lock:
        if bg.is_file() and _valid_jpeg(bg):
            return bg
        from PIL import Image
        width, height = 1920, 1080
        rows = []
        for y in range(height):
            t = y / height
            rows.append(bytes((int(14 + 26 * t), int(16 + 8 * t), int(28 + 54 * t))) * width)
        image = Image.frombytes("RGB", (width, height), b"".join(rows))
        tmp = assets / f"sample_bg.{uuid.uuid4().hex[:8]}.jpg"
        try:
            image.save(tmp, quality=90)
            os.replace(tmp, bg)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        return bg


def _prune_style_previews(now: Optional[float] = None) -> int:
    """Trim the cache: stale scratch work, orphan subtitles, old versions, old clips.

    Returns the number of removed entries so the caller can log a sweep.
    """
    now = time.time() if now is None else now
    removed = 0
    try:
        tmp_dir = PREVIEW_DIR / "tmp"
        if tmp_dir.is_dir():
            for path in list(tmp_dir.iterdir()):
                try:
                    if path.is_file() and now - path.stat().st_mtime > _PREVIEW_TMP_AGE:
                        path.unlink(missing_ok=True)
                        removed += 1
                except OSError:
                    pass

        current = f"v{PREVIEW_VERSION}"
        for child in list(PREVIEW_DIR.iterdir()):
            try:
                if child.is_dir() and child.name.startswith("v") and child.name != current:
                    shutil.rmtree(child, ignore_errors=True)
                    removed += 1
                elif child.is_file() and (child.name == "_sample_bg.jpg" or child.suffix == ".mp4"):
                    # Legacy layout: flat clips and the backdrop at the cache root.
                    child.unlink(missing_ok=True)
                    removed += 1
                elif child.is_file() and child.suffix == ".ass" and now - child.stat().st_mtime > _PREVIEW_TMP_AGE:
                    child.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                pass

        clips = []
        version_dir = PREVIEW_DIR / current
        if version_dir.is_dir():
            for path in version_dir.glob("*.mp4"):
                try:
                    clips.append((path.stat().st_mtime, path))
                except OSError:
                    pass
        clips.sort(key=lambda item: item[0], reverse=True)
        for index, (mtime, path) in enumerate(clips):
            if (index >= _PREVIEW_MAX_FILES or now - mtime > _PREVIEW_MAX_AGE
                    or not _preview_clip_ok(path)):
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass

        media_dir = PREVIEW_DIR / "_media"
        media = []
        if media_dir.is_dir():
            for path in media_dir.iterdir():
                try:
                    media.append((path.stat().st_mtime, path))
                except OSError:
                    pass
        media.sort(key=lambda item: item[0], reverse=True)
        for index, (mtime, path) in enumerate(media):
            if index >= _PREVIEW_MEDIA_FILES or now - mtime > _PREVIEW_MAX_AGE:
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
    except OSError:
        return removed
    if removed:
        print(f"[previews] pruned {removed} cache entr{'y' if removed == 1 else 'ies'}")
    return removed


# ─── Style presets (single-user, stored next to the app) ────────────────────

PRESETS_FILE = BASE_DIR / "data" / "style_presets.json"
_PRESETS_MAX = 50


def _load_style_presets() -> list:
    try:
        data = json.loads(PRESETS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    presets = data.get("presets") if isinstance(data, dict) else data
    if not isinstance(presets, list):
        return []
    return [item for item in presets if isinstance(item, dict) and item.get("id")]


def _save_style_presets(presets: list) -> None:
    """Atomic write: a crash mid-save must not lose every saved preset."""
    PRESETS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = PRESETS_FILE.with_name(f"{PRESETS_FILE.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps({"version": 1, "presets": presets}, indent=2,
                                  ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, PRESETS_FILE)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _preset_name(value) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]", " ", str(value or "")).strip()
    return text[:40]


def _preset_values(body: dict) -> dict:
    """Validate and sanitise one preset payload. Raises ValueError."""
    style_id = str(body.get("style_id") or body.get("lyric_style") or "classic")
    if style_id not in proc.STYLE_SPECS:
        raise ValueError("Unknown lyric style.")
    name = _preset_name(body.get("name"))
    if not name:
        raise ValueError("Give the preset a name.")
    try:
        size = int(body.get("font_size") or 90)
    except (TypeError, ValueError):
        size = 90
    return {
        "name": name,
        "style_id": style_id,
        "style_options": proc.parse_style_options(style_id, body.get("style_options")),
        "font_name": _safe_preview_font(body.get("font_name")),
        "font_size": max(10, min(150, size)),
        "active_color": _safe_preview_colour(body.get("active_color"), "#FFFFFF"),
        "upcoming_color": _safe_preview_colour(body.get("upcoming_color"), "#FF0000"),
        "sung_color": _safe_preview_colour(body.get("sung_color"), "#FFFFFF"),
    }


@router.get("/api/style_presets")
def list_style_presets():
    return {"presets": _load_style_presets()}


@router.post("/api/style_presets")
async def create_style_preset(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "Expected a JSON object."}, status_code=400)
    try:
        values = _preset_values(body)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    presets = _load_style_presets()
    if len(presets) >= _PRESETS_MAX:
        return JSONResponse(
            {"error": f"Keep at most {_PRESETS_MAX} presets — delete one first."},
            status_code=409,
        )
    preset = {"id": uuid.uuid4().hex[:8], **values, "created_at": time.time()}
    presets.append(preset)
    try:
        _save_style_presets(presets)
    except OSError as exc:
        return JSONResponse({"error": f"Could not save the preset: {exc}"}, status_code=500)
    return preset


@router.patch("/api/style_presets/{preset_id}")
async def rename_style_preset(preset_id: str, request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)
    name = _preset_name(body.get("name") if isinstance(body, dict) else "")
    if not name:
        return JSONResponse({"error": "Give the preset a name."}, status_code=400)
    presets = _load_style_presets()
    for preset in presets:
        if preset.get("id") == preset_id:
            preset["name"] = name
            try:
                _save_style_presets(presets)
            except OSError as exc:
                return JSONResponse({"error": f"Could not save: {exc}"}, status_code=500)
            return preset
    return JSONResponse({"error": "Preset not found."}, status_code=404)


@router.delete("/api/style_presets/{preset_id}")
def delete_style_preset(preset_id: str):
    presets = _load_style_presets()
    kept = [preset for preset in presets if preset.get("id") != preset_id]
    if len(kept) == len(presets):
        return JSONResponse({"error": "Preset not found."}, status_code=404)
    try:
        _save_style_presets(kept)
    except OSError as exc:
        return JSONResponse({"error": f"Could not save: {exc}"}, status_code=500)
    return {"deleted": preset_id}


def _preview_payload(body: dict):
    """Validate a preview request and build its cache payload.

    Shared by the endpoint and the startup prewarm so both hash the same
    defaults. Raises ValueError with a user-facing message.
    """
    style_id = str(body.get("lyric_style") or "classic")
    if style_id not in proc.STYLE_SPECS:
        style_id = "classic"
    options = proc.parse_style_options(style_id, body.get("style_options"))

    try:
        size = int(body.get("font_size") or 90)
    except (TypeError, ValueError):
        size = 90
    size = max(10, min(150, size))

    payload = {
        "style": style_id,
        "font": _safe_preview_font(body.get("font_name")),
        "size": size,
        "active": _safe_preview_colour(body.get("active_color"), "#FFFFFF"),
        "upcoming": _safe_preview_colour(body.get("upcoming_color"), "#FF0000"),
        "sung": _safe_preview_colour(body.get("sung_color"), "#FFFFFF"),
        "highlight": bool(body.get("word_highlight", True)),
        "options": options,
    }

    media_hash = str(body.get("media_hash") or "").strip().lower()
    media_path = None
    if media_hash:
        if not re.fullmatch(r"[0-9a-f]{12}", media_hash):
            raise ValueError("Unknown background image.")
        media_path = _preview_media_dir() / f"{media_hash}.jpg"
        if not media_path.is_file():
            raise ValueError("Unknown background image.")
        payload["media"] = media_hash
    else:
        payload["media"] = "default"

    return payload, style_id, options, size, media_path


@router.post("/api/style_preview/media")
async def upload_style_preview_media(file: UploadFile = File(...)):
    """Store a user backdrop (content-addressed) for sample renders."""
    data = await file.read(_PREVIEW_MEDIA_MAX + 1)
    if len(data) > _PREVIEW_MEDIA_MAX:
        return JSONResponse({"error": "That image is too large (8 MB max)."}, status_code=413)
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(data)) as raw:
            image = ImageOps.exif_transpose(raw).convert("RGB")
        image = ImageOps.fit(image, (1920, 1080), method=Image.LANCZOS)
    except Exception:
        return JSONResponse({"error": "That file is not a readable image."}, status_code=400)

    digest = hashlib.sha1(data).hexdigest()[:12]
    folder = _preview_media_dir()
    path = folder / f"{digest}.jpg"
    if not path.is_file():
        tmp = folder / f"{digest}.{uuid.uuid4().hex[:8]}.jpg"
        try:
            image.save(tmp, "JPEG", quality=88)
            os.replace(tmp, path)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    return {"hash": digest}


@router.post("/api/style_preview")
async def create_style_preview(request: Request):
    """Render (or reuse) a short sample clip for one style and its tweaks.

    The cache key covers every input that affects the picture, so switching
    back to a style you already tried returns the existing file immediately.
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "Expected a JSON object."}, status_code=400)

    try:
        payload, style_id, options, size, media_path = _preview_payload(body)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    global _preview_waiting, _preview_pruned

    key = _style_preview_key(payload)
    filename = f"v{PREVIEW_VERSION}-{key}.mp4"
    path = _preview_dir() / filename
    url = f"/api/style_preview/{filename}"

    if _preview_clip_ok(path):
        return {"url": url, "cached": True}

    if not _preview_pruned:
        _preview_pruned = True
        _prune_style_previews()

    if _preview_waiting >= _PREVIEW_MAX_QUEUED:
        return JSONResponse(
            {"error": "Too many previews queued. Try again in a moment."},
            status_code=429,
        )

    _preview_waiting += 1
    try:
        # One render per key: a double-click or two slow sliders cannot race on
        # the same output file. The lock is dropped again once nobody needs it.
        lock = _preview_locks.setdefault(key, asyncio.Lock())
        lock._preview_waiters = getattr(lock, "_preview_waiters", 0) + 1
        try:
            async with lock:
                if _preview_clip_ok(path):
                    return {"url": url, "cached": True}
                bg = media_path or _preview_assets()
                tmp_path = _preview_tmp_dir() / f"{key}.{uuid.uuid4().hex[:8]}.mp4"
                loop = asyncio.get_running_loop()
                try:
                    async with _get_preview_gate():
                        await loop.run_in_executor(
                            None,
                            lambda: proc.render_style_preview(
                                bg, tmp_path,
                                lyric_style=style_id,
                                font_name=payload["font"],
                                font_size=size,
                                active_color=payload["active"],
                                upcoming_color=payload["upcoming"],
                                sung_color=payload["sung"],
                                word_highlight=payload["highlight"],
                                style_options=options,
                            ),
                        )
                    # Publish only a finished render, so a timeout or a killed
                    # ffmpeg never leaves a partial clip answering cache hits.
                    os.replace(tmp_path, path)
                except Exception as exc:
                    print(f"[previews] render failed: {exc}")
                    return JSONResponse({"error": "Preview render failed."}, status_code=500)
                finally:
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                _prune_style_previews()
        finally:
            lock._preview_waiters -= 1
            if (lock._preview_waiters <= 0 and not lock.locked()
                    and _preview_locks.get(key) is lock):
                _preview_locks.pop(key, None)
    finally:
        _preview_waiting -= 1

    return {"url": url, "cached": False}


@router.get("/api/style_preview/{filename}")
def style_preview_file(filename: str):
    """Serve a cached sample. Keys are content hashes, so these never change."""
    if not _PREVIEW_NAME_RE.match(filename):
        return JSONResponse({"error": "Not found"}, status_code=404)
    path = _preview_dir() / filename
    if not _preview_clip_ok(path):
        return JSONResponse({"error": "Not found"}, status_code=404)
    return FileResponse(
        str(path),
        media_type="video/mp4",
        headers={"Cache-Control": "public, max-age=604800, immutable"},
    )


# ─── Prewarm the default samples ───────────────────────────────────────────

async def _prewarm_previews(jobs: dict) -> None:
    """Render the default sample for every style once, in the background.

    Best-effort: it waits for the app to settle, gives up as soon as a real job
    is waiting, and never raises into the startup task. Set PREVIEW_PREWARM=0
    to turn it off.
    """
    if os.getenv("PREVIEW_PREWARM", "1").strip().lower() in ("0", "false", "off", "no"):
        return
    await asyncio.sleep(5)
    loop = asyncio.get_running_loop()

    for style_id, style in proc.STYLE_SPECS.items():
        try:
            if any(job.get("status") in ("queued", "running")
                   for job in list(jobs.values())):
                return
            body = {
                "lyric_style": style_id,
                "font_name": style.preferred_font or style.font,
                "font_size": 90,
                "active_color": "#FFFFFF",
                "upcoming_color": "#FF0000",
                "sung_color": "#FFFFFF",
                "word_highlight": True,
                "style_options": {},
            }
            payload, _, options, size, _media = _preview_payload(body)
            key = _style_preview_key(payload)
            path = _preview_dir() / f"v{PREVIEW_VERSION}-{key}.mp4"
            if _preview_clip_ok(path):
                continue
            bg = _preview_assets()
            tmp_path = _preview_tmp_dir() / f"{key}.{uuid.uuid4().hex[:8]}.mp4"
            try:
                async with _get_preview_gate():
                    await loop.run_in_executor(
                        None,
                        lambda: proc.render_style_preview(
                            bg, tmp_path,
                            lyric_style=style_id,
                            font_name=payload["font"],
                            font_size=size,
                            active_color=payload["active"],
                            upcoming_color=payload["upcoming"],
                            sung_color=payload["sung"],
                            word_highlight=payload["highlight"],
                            style_options=options,
                        ),
                    )
                os.replace(tmp_path, path)
            finally:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        except Exception as exc:
            print(f"[previews] prewarm {style_id} failed: {exc}")
