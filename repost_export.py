"""Hand a finished lyrics video to RepostFlow through a folder it watches.

Three files are written per video:
    <name>.mp4           the video
    <name>.jpg           the thumbnail
    <name>.repost.json   title, description and tags

RepostFlow registers the video when the .mp4 appears, so it is renamed into
place last, after the other two are complete. Nothing is uploaded from here.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

_DEFAULT_FOLDER = Path(__file__).resolve().parent / "repostflow_outbox"


def outbox() -> Path:
    """The folder RepostFlow should watch (override with LYRIC_REPOSTFLOW_DIR)."""
    return Path(os.getenv("LYRIC_REPOSTFLOW_DIR") or _DEFAULT_FOLDER)


def details(title: str, artist: str) -> dict:
    """Suggested YouTube title, description and tags; editable in RepostFlow."""
    title = " ".join((title or "").split()) or "Untitled"
    artist = " ".join((artist or "").split())
    name = f"{artist} - {title}" if artist else title
    credit = f"{title} by {artist}" if artist else title
    return {
        # YouTube allows 100 characters in a title.
        "title": f"{name[:91].rstrip()} (Lyrics)",
        "description": f"Lyrics video for {credit}.",
        "tags": [tag for tag in (artist, title, "lyrics", "lyric video") if tag],
    }


def export(video: Path, thumbnail: Path | None, title: str, artist: str, job_id: str) -> dict:
    """Copy one render into the outbox. Sending the same render twice is a no-op."""
    info = details(title, artist)
    folder = outbox()
    folder.mkdir(parents=True, exist_ok=True)

    name = re.sub(r"[^\w .\-]", "_", info["title"][: -len(" (Lyrics)")]).strip(" .") or "lyrics"
    # The job and render time keep two songs, or two renders, from colliding.
    stem = f"{name[:80]} [{job_id[:8]}-{int(video.stat().st_mtime)}]"
    target = folder / f"{stem}.mp4"
    if target.exists():
        return {"file": target.name, "folder": str(folder), "title": info["title"], "already": True}

    if thumbnail and thumbnail.is_file():
        shutil.copyfile(thumbnail, folder / f"{stem}.jpg")
        info["thumbnail"] = f"{stem}.jpg"
    (folder / f"{stem}.repost.json").write_text(
        json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    partial = folder / f"{stem}.mp4.part"   # ignored by the folder watcher
    try:
        shutil.copyfile(video, partial)
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    return {"file": target.name, "folder": str(folder), "title": info["title"], "already": False}
